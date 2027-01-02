{{/*
  installer umbrella — helpers (adapted from krateo-openstack-blueprint osh.* helpers).
  Unlike openstack, each component pins its OWN chart version, so the served CRD
  apiVersion is derived per-component from that component's version.
*/}}

{{/* Served apiVersion for a component's generated CRD, from its version string.
     "0.22.2" -> "composition.krateo.io/v0-22-2" */}}
{{- define "inst.apiVersion" -}}
{{- $ver := index . 0 -}}
{{- printf "composition.krateo.io/v%s" ($ver | toString | replace "." "-") -}}
{{- end -}}

{{/* Image for the installer's own lifecycle hook Jobs (self-bootstrap waves + the pre/post-delete
     teardown/cleanup reapers). These hooks only ever run `kubectl` inside `/bin/sh` poll loops
     (no helm/jq/yq/kustomize), so they use the minimal official-family alpine/kubectl (~21MB
     compressed, busybox shell) instead of alpine/k8s (~250MB compressed / 822MB unpacked). The
     smaller pull keeps every hook Job inside its activeDeadlineSeconds on fresh multi-node clusters
     where the fat image previously blew the 300s self-register/self-instance budget (#66). Pinned to
     kubectl 1.37.x: one minor above the installer's k8s>=1.36 floor, the most kubectl's skew policy allows (was 1.36.3; 1.31 before that, already skewed). Single source
     of truth: a pure template constant, NOT a values key, so it never has to be threaded through
     values.schema.json / the crdgen'd Installer CRD / the composition-mode CR (cf. #68). */}}
{{- define "inst.hookImage" -}}alpine/kubectl:1.37.4{{- end -}}

{{/* Optional CompositionDefinition spec.chart extras (registry-level): insecureSkipVerifyTLS
     and credentials, rendered ONLY when set so the chart spec stays minimal on public
     registries. arg: (list $). passwordRef.namespace defaults to the krateo namespace.
     Used by Pass A (definitions.yaml) and the self-bootstrap installer CD. */}}
{{/* Emit spec.chart extras (credentials + insecureSkipVerifyTLS) for a chart pull.
     args: (list $top $effectiveRepo) — $effectiveRepo is the OCI registry base the pull uses
     (a component's `default ociRepo $c.repo`, or ociRepo for the umbrella's own chart).

     Two modes, keyed on registryAuth.registries (see values.yaml / #23):
     - registries[] NON-EMPTY: registry-keyed. Emit ONLY the entry whose `repo` matches
       $effectiveRepo; a pull whose registry has no entry gets NO credentials, so a token is
       never presented to a registry it does not belong to. The global username/passwordRef are
       ignored in this mode.
     - registries[] EMPTY (default): legacy — the global registryAuth credentials apply to every
       pull when enabled (backward-compatible, unchanged).
     insecureSkipVerifyTLS: the global toggle applies to every pull; a matched registries[] entry
     may raise it for its own registry. */}}
{{- define "inst.chartExtras" -}}
{{- $top := index . 0 -}}
{{- $repo := index . 1 -}}
{{- $ra := $top.Values.registryAuth -}}
{{- $registries := $ra.registries | default list -}}
{{- $lines := list -}}
{{- $cred := dict -}}
{{- $hasCred := false -}}
{{- $insecure := $ra.insecureSkipVerifyTLS -}}
{{- if $registries -}}
{{- range $r := $registries -}}
{{- if eq ($r.repo | toString) ($repo | toString) -}}
{{- if $r.passwordRef -}}{{- $cred = $r -}}{{- $hasCred = true -}}{{- end -}}
{{- if $r.insecureSkipVerifyTLS -}}{{- $insecure = true -}}{{- end -}}
{{- end -}}
{{- end -}}
{{- else if $ra.enabled -}}
{{- $cred = $ra -}}{{- $hasCred = true -}}
{{- end -}}
{{- if $insecure -}}
{{- $lines = append $lines "insecureSkipVerifyTLS: true" -}}
{{- end -}}
{{- if $hasCred -}}
{{- $ns := $cred.passwordRef.namespace | default $top.Values.namespaces.krateo -}}
{{- $lines = append $lines (printf "credentials:\n  username: %s\n  passwordRef:\n    name: %s\n    namespace: %s\n    key: %s" ($cred.username | quote) ($cred.passwordRef.name | quote) ($ns | quote) ($cred.passwordRef.key | quote)) -}}
{{- end -}}
{{- join "\n" $lines -}}
{{- end -}}

{{/* The name of the image-pull dockerconfigjson Secret the installer derives from registryAuth (see
     templates/imagepull-secret.yaml) and injects into the components that ship PRIVATE krateo-agentiko
     IMAGES (autopilot's repo-mcp-server, core-provider-agent's chart-gate, agentgateway-policies' cert-replay
     hop — see inst.privateImageComponents). registryAuth.imagePullSecretName
     overrides the default so a caller can point at a pre-existing dockerconfigjson Secret instead. arg: $top */}}
{{- define "inst.imagePullSecretName" -}}
{{- .Values.registryAuth.imagePullSecretName | default "krateo-registry-image-pull" -}}
{{- end -}}

{{/* SINGLE source of truth for the components that ship PRIVATE krateo-agentiko IMAGES and expose an
     imagePullSecrets knob their chart documents as "wired from registryAuth". `path` is the FULL (dot-free)
     location of that knob inside the component spec, INCLUDING the final key: the injection walks all but the
     last segment as nested maps and sets the last segment to the pull-secret list, so a knob at ANY depth works
     (mcpServers.repoSearch.imagePullSecrets, or the cert-replay hop's certReplayHop.image.pullSecrets). Shared by
     compositions.yaml (the injection target) and inst.imagePullAuths (which registries to derive image-pull
     creds for) so the two lists can never drift. Add a component here to wire its image pull. arg: $top */}}
{{- define "inst.privateImageComponents" -}}
components:
- name: repo-mcp-server
  path:
  - imagePullSecrets
- name: structure-graph-mcp-server
  path:
  - imagePullSecrets
- name: config-refs-mcp-server
  path:
  - imagePullSecrets
- name: agentiko-portal-mcp-server
  path:
  - imagePullSecrets
- name: web-search-mcp-server
  path:
  - imagePullSecrets
- name: core-provider-agent
  path:
  - mcpServers
  - chartGate
  - imagePullSecrets
- name: agentgateway-policies
  path:
  - certReplayHop
  - image
  - pullSecrets
- name: agentgateway-policies
  path:
  - uiTokenHop
  - image
  - pullSecrets
{{/* kagent's PER-USER tool server runs a private krateo-agentiko build (the token-leak fix). The
     path is the SIBLING key toolImagePullSecrets, and NOT the pullSecrets inside toolImage.

     THE CONCLUSION SURVIVES kagent 0.1.23 AND ITS REASON DOES NOT, which is why this is rewritten
     rather than left alone. Until 0.1.22 the argument was: toolImage's schema REQUIRED repository
     and digest, crdgen carries chart `required` into the composition CRD, and the injection below
     CREATES the parent object while setting only the leaf -- so aiming at toolImage would write it
     with neither required sibling and the apiserver would reject the Kagent CR.

     0.1.23 removes `digest` from values entirely: the digest now comes from the chart's own helper,
     so no stored value can override it. toolImage has NO `required` left, and the schema's ONLY
     `required` anywhere is perUserRbac.toolImagePullSecrets.items: [name]. The old argument is gone.

     AIMING INSIDE toolImage IS STILL REFUSED, by a different mechanism: toolImage keeps
     `additionalProperties: false` and its declared properties are exactly [pullPolicy, repository].
     `pullSecrets` is not among them, so the injection is refused at CHART LOAD rather than by the
     apiserver. Same outcome, earlier and louder.

     Measured on the PUBLISHED 0.1.23 schema, not taken from the release note. Only the UPSTREAM
     sub-chart tool path is public; this one needs the cred. */}}
- name: kagent
  path:
  - perUserRbac
  - toolImagePullSecrets
- name: alert-provider
  path:
  - imagePullSecrets
{{/* zendesk-kog's wrapper plugin runs a PRIVATE krateo-blueprints image. Its Deployment has no
     render guard, so it runs on every install of the component regardless of which Zendesk kinds
     are enabled -- the pull secret is mandatory, not conditional. This is the first entry on
     krateo-blueprints rather than krateo-agentiko; the dockerconfigjson auths map is host-keyed and
     both are ghcr.io, so they collapse into one host entry. */}}
- name: zendesk-kog
  path:
  - plugin
  - imagePullSecrets
{{/* agentiko-mcp-server (the agentiko bridge) runs the PRIVATE ghcr.io/krateo-agentiko/agentiko-mcp-server
     image (anonymous token exchange answers 401). Its chart's top-level imagePullSecrets is rendered
     into the Deployment, so without this entry the pod is ImagePullBackOff. */}}
- name: agentiko-mcp-server
  path:
  - imagePullSecrets
{{- end -}}

{{/* inst.imagePullAuths — the image-pull credential REFERENCES for the private-image components, as a JSON
     array of {host, username, secretName, secretNamespace, secretKey}, deduped to ONE entry per distinct
     image-registry host (a dockerconfigjson auths map is host-keyed). The current pins put both private-image
     components on the same agentiko repo, so they collapse to a single host entry; if two private-image
     components were ever on different credentials at the SAME host, the last one iterated would win — add a
     per-component secret then. Selects each credential the SAME way inst.chartExtras selects the CHART-pull cred,
     so the token that pulls a private IMAGE is exactly the one that authorizes that component's registry:
       - registries[] NON-EMPTY: the entry whose `repo` matches the component's effective repo
         (default ociRepo $c.repo). A component whose registry has no entry contributes nothing, so a token
         is never presented to a registry it does not belong to — and a same-host collision is impossible
         because we key off each private-image component's OWN repo, not the raw registries[] list.
       - registries[] EMPTY: the global registryAuth credential (only when enabled), host taken from the
         component's own repo (correct even if the images ever move off ociRepo's host).
     Lookup-FREE (returns refs, not tokens) so it is cheap enough to double as the inst.imagePullOn predicate;
     imagepull-secret.yaml resolves the token Secret and assembles the dockerconfigjson. Empty output means
     nothing is derivable. arg: (list $top) */}}
{{- define "inst.imagePullAuths" -}}
{{- $top := index . 0 -}}
{{- $ra := $top.Values.registryAuth -}}
{{- $registries := $ra.registries | default list -}}
{{- $names := list -}}
{{- range (include "inst.privateImageComponents" $top | fromYaml).components -}}{{- $names = append $names .name -}}{{- end -}}
{{- $byHost := dict -}}
{{- range $c := (include "inst.componentsYaml" $top | fromYaml).components -}}
{{- if has $c.name $names -}}
{{- $repo := default $top.Values.ociRepo $c.repo -}}
{{- $host := regexReplaceAll "^oci://" ($repo | toString) "" | splitList "/" | first -}}
{{- $cred := dict -}}{{- $has := false -}}
{{- if $registries -}}
{{- range $r := $registries -}}
{{- if and (eq ($r.repo | toString) ($repo | toString)) $r.passwordRef -}}{{- $cred = $r -}}{{- $has = true -}}{{- end -}}
{{- end -}}
{{- else if and $ra.enabled $ra.passwordRef.name -}}
{{- $cred = $ra -}}{{- $has = true -}}
{{- end -}}
{{- if $has -}}
{{- $ns := $cred.passwordRef.namespace | default $top.Values.namespaces.krateo -}}
{{- $_ := set $byHost $host (dict "host" $host "username" $cred.username "secretName" $cred.passwordRef.name "secretNamespace" $ns "secretKey" $cred.passwordRef.key) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- if $byHost -}}{{- values $byHost | toJson -}}{{- end -}}
{{- end -}}

{{/* Is registryAuth image-pull wiring active? The SINGLE predicate shared by the derived-Secret render
     (imagepull-secret.yaml) and the componentValues injection (compositions.yaml) so the two can never
     drift into a dangling reference. True when registryAuth is active (enabled, or registries[] set — which
     is self-contained like inst.chartExtras) AND either the caller supplied a pre-existing imagePullSecretName
     (BYO) OR inst.imagePullAuths resolves at least one derivable credential (global-mode passwordRef, or a
     registries[] entry matching a private-image component's registry). arg: $top */}}
{{- define "inst.imagePullOn" -}}
{{- $ra := .Values.registryAuth -}}
{{- $active := or $ra.enabled (gt (len ($ra.registries | default list)) 0) -}}
{{- if and $active $ra.imagePullSecretName -}}true
{{- else if ne (include "inst.imagePullAuths" (list .)) "" -}}true
{{- end -}}
{{- end -}}

{{/* Is a feature flag enabled? args: (list $ "featureName"); empty featureName => true.
     Final feature set: coreProvider (engine marker, gates nothing), coreAgents (base agent layer),
     portal (the non-agent platform: authn/snowplow/frontend/portal + portal-starter + the
     observability stack), oasgenProvider, specialistAgents, agentGateway. Every component gates
     on its flag. */}}
{{/* No feature is force-enabled: every component gates on its feature flag, so a minimal
     "agent-only" install (just the autopilot + installer-agent) can disable the platform and let
     the agent provision it later by editing the Installer CR. Defaults in values.yaml are all true,
     so a plain `helm install` still brings up the full platform. */}}
{{- define "inst.coreFeatures" -}}{{- end -}}
{{/*
inst.compEnabled — is this COMPONENT's feature gate on? args: (list $top $c)

`feature` OR ANY entry in `alsoFeatures`. Use this wherever a COMPONENT decides; use
inst.featureEnabled directly only for a literal feature name.

WHY `alsoFeatures` AND NOT A LIST IN `feature`. A component several features need is owned by none
of them: cloudnative-pg is Keycloak's database today and kagent's tomorrow. Gating it on `keycloak`
alone would mean enabling Keycloak to get a Postgres operator; moving it to a dedicated feature
alone would turn it OFF underneath the Keycloak already using it. So it names one and also-names
the other.

The shape matters and is not a style choice. `properties.components.items` feeds crdgen VERBATIM
and becomes the Installer CRD's structural schema, and self-bootstrap applies the fully rendered pin
list as spec.components[] against it. A `oneOf`/type-union on `feature` would therefore be a CRD
shape, and crdgen's primaryType() keeps only the FIRST type of a union — the documented
int-or-string trap — so `feature` would likely compile as `string` and the apiserver would reject
every pin list carrying an array. `alsoFeatures` is `array of string`, which this schema already
ships and installs (deps, requiresApiGroups, configKeys, readerGroups).

This answers only "may this component be enabled". What must be HEALTHY before it renders is
`deps`, which is separate and unaffected.

WHY `requiresFeatures`. `alsoFeatures` is ANY-of: a component several features need, owned by none.
`requiresFeatures` is ALL-of: a component that is useless without ANOTHER feature's component.
Enabled = (`feature` OR any `alsoFeatures`) AND every `requiresFeatures` AND NO `unlessFeatures`.
Absent or empty is vacuously true, so a pin that does not carry it behaves exactly as before.

WHY `unlessFeatures`. `requiresFeatures` is ALL-of ON; `unlessFeatures` is NONE-of ON: a component
that must step aside when another feature's component already provides the same thing. The case
that needed it: gateway-api-crds (feature ingress) renders the five Gateway API CRDs, and
agentgateway-controller (feature agentGateway) bundles gateway-api-crds as a subchart and renders
the same five. Two helm releases cannot own one cluster-scoped CRD set, so gateway-api-crds names
`unlessFeatures: [agentGateway]` and the controller is the sole owner whenever agentGateway is on.
`feature` cannot say it (it has no negation), and the exclusion that used to refuse the pair at
render time (feature-exclusions.yaml, #557) was a stopgap for exactly this. Same array-of-string
shape as `requiresFeatures`, for the same crdgen reason.

Neither existing key can say it. `deps` is an ORDERING constraint only: inst.depsReady SKIPS a dep
whose own feature is disabled. That is how installer 0.3.474 broke krateo-demo: builder-gate
(`feature: portal`, `deps: [portal, kagent]`) was emitted on a portal-ON / coreAgents-OFF cluster,
and chart-inspector 500'd on the RemoteMCPServer kind. `requiresApiGroups` keys on RENDERABILITY (is
the group's CRD served), so using it for "useless without X" is a proxy, and a wrong one when the
component renders none of that group's kinds.
*/}}
{{- define "inst.compEnabled" -}}
{{- $top := index . 0 -}}{{- $c := index . 1 -}}
{{- $on := include "inst.featureEnabled" (list $top $c.feature) -}}
{{- if ne $on "true" -}}
{{- range $f := (default list $c.alsoFeatures) -}}
{{- if eq (include "inst.featureEnabled" (list $top $f)) "true" -}}{{- $on = "true" -}}{{- end -}}
{{- end -}}
{{/* fallbackFor.features: an ANY-of route as well; whether the component is then EMITTED is decided by
     inst.steppedAside (Pass B only), so the CompositionDefinition stays registered either way. */}}
{{- range $f := (default list (default dict $c.fallbackFor).features) -}}
{{- if eq (include "inst.featureEnabled" (list $top $f)) "true" -}}{{- $on = "true" -}}{{- end -}}
{{- end -}}
{{- end -}}
{{- range $f := (default list $c.requiresFeatures) -}}
{{- if ne (include "inst.featureEnabled" (list $top $f)) "true" -}}{{- $on = "" -}}{{- end -}}
{{- end -}}
{{- range $f := (default list $c.unlessFeatures) -}}
{{- if eq (include "inst.featureEnabled" (list $top $f)) "true" -}}{{- $on = "" -}}{{- end -}}
{{- end -}}
{{- $on -}}
{{- end -}}

{{/* inst.steppedAside -- "true" when a component enabled ONLY through its `fallbackFor` features must NOT be
     emitted because the cluster already serves its `fallbackFor.apiGroups` and the component is not already
     under this installer's management; else "". args: (list $top $c $allCRDs). Pass B only (it reads the CRDs
     the caller looked up). "Ours" = the component's own Composition exists: the installer creates it before
     its release, so there is no gap, and from the next render on it keeps the component in place (also when
     the served group then comes from our own release). Every other installation of the group is foreign,
     including a hand release with the component's own name and namespace: through this route it is neither
     adopted, nor re-valued, nor downgraded. A component that a primary route (`feature`, `alsoFeatures`)
     enables is never stepped aside: those always install or adopt (the component's `namespace` adopts a hand
     release of the same name, installer#1082). On a first installation no CRD is served yet, so the first
     render emits the Composition; the next render finds it. */}}
{{- define "inst.steppedAside" -}}
{{- $top := index . 0 -}}{{- $c := index . 1 -}}{{- $allCRDs := index . 2 -}}
{{- $fb := default dict $c.fallbackFor -}}
{{- if and $fb.features $fb.apiGroups -}}
{{- $primary := include "inst.featureEnabled" (list $top $c.feature) -}}
{{- range $f := (default list $c.alsoFeatures) -}}{{- if eq (include "inst.featureEnabled" (list $top $f)) "true" -}}{{- $primary = "true" -}}{{- end -}}{{- end -}}
{{- $fall := "" -}}
{{- range $f := $fb.features -}}{{- if eq (include "inst.featureEnabled" (list $top $f)) "true" -}}{{- $fall = "true" -}}{{- end -}}{{- end -}}
{{- if and (ne $primary "true") $fall -}}
{{- $served := "" -}}
{{- range $crd := $allCRDs -}}
{{- if has $crd.spec.group $fb.apiGroups -}}
{{- $isServed := "" -}}{{- range $crd.spec.versions -}}{{- if .served -}}{{- $isServed = "true" -}}{{- end -}}{{- end -}}
{{- if $isServed -}}
{{- $served = "true" -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- if and $served (ne (include "inst.compositionExistsAny" (list $top $c.kind $c.name $allCRDs $c.namespace)) "true") -}}true{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/* inst.gatewayTypes -- "true" when this installation HAS the Gateway API types or has a component that brings them enabled; else "".
     args: (list $top $components $allCRDs). Read by the cert-manager block of compositions.yaml: cert-manager 0.10.0 ships
     config.gatewayAPI.enabled TRUE, and a controller started with it and no Gateway API CRDs in the cluster EXITS ("the Gateway API CRDs
     do not seem to be present, but ExperimentalGatewayAPISupport is set to true"): crash-loop, every Certificate waits, and under
     features.cnpgBackups the barman-cloud plugin stays withheld behind it. cert-manager is installed for cnpgBackups and internalTls with
     NO Gateway API types, so the switch has to follow what the installation really has.
     "Has" is read from the pins, not from a list kept here by hand: the component that renders the types is gateway-api-crds, and its own
     `unlessFeatures` names the features whose components bundle the very same CRDs and so make it step aside (agentGateway: the
     agentgateway-controller chart). The types are therefore on the way when that component is enabled OR any of those features is on. A
     cluster that already SERVES the group (a hand install, a platform's own) has them as well. Nothing is looked up for a CRD that is only
     being created by this very render: on a first installation the feature route above answers. */}}
{{- define "inst.gatewayTypes" -}}
{{- $top := index . 0 -}}{{- $components := index . 1 -}}{{- $allCRDs := index . 2 -}}
{{- $on := "" -}}
{{- range $p := $components -}}
{{- if eq $p.name "gateway-api-crds" -}}
{{- if eq (include "inst.compEnabled" (list $top $p)) "true" -}}{{- $on = "true" -}}{{- end -}}
{{- range $f := (default list $p.unlessFeatures) -}}{{- if eq (include "inst.featureEnabled" (list $top $f)) "true" -}}{{- $on = "true" -}}{{- end -}}{{- end -}}
{{- end -}}
{{- end -}}
{{- range $crd := $allCRDs -}}
{{- if eq $crd.spec.group "gateway.networking.k8s.io" -}}
{{- range $crd.spec.versions -}}{{- if .served -}}{{- $on = "true" -}}{{- end -}}{{- end -}}
{{- end -}}
{{- end -}}
{{- $on -}}
{{- end -}}

{{/* inst.digSafe -- sprig's dig that treats a null or non-map step as ABSENT. args: (dict "from" <map> "path" (list "a" "b") "default" X). Returns JSON {"v": value}.
     sprig's dig stops the whole render with "interface conversion: interface {} is nil, not map[string]interface {}" when an
     intermediate value is null, and inst.featureEnabled runs for every component of every render, so one explicit null written
     by an operator (or by the unset mechanism) must not be able to stop the umbrella. A leaf that is itself null returns the default. */}}
{{- define "inst.digSafe" -}}
{{- $cur := .from -}}
{{- $ok := true -}}
{{- range $k := .path -}}
{{- if and $ok (kindIs "map" $cur) (hasKey $cur $k) -}}{{- $cur = index $cur $k -}}{{- else -}}{{- $ok = false -}}{{- end -}}
{{- end -}}
{{- if and $ok (not (kindIs "invalid" $cur)) -}}{{- dict "v" $cur | toJson -}}{{- else -}}{{- dict "v" .default | toJson -}}{{- end -}}
{{- end -}}

{{/* inst.namespaceEmittable -- "true" when this release may emit Namespace <ns>, "" otherwise. args: (list $top "<ns>" $nsDone).
     THE ONE GUARD for every Namespace this chart emits (definitions.yaml: a blueprint's namespace and openstack-system):
       - the dict $nsDone is the set of namespaces whose document was already emitted in this render, so one name is
         never rendered twice (two documents of one name collide); the caller sets the key when it emits;
       - the Namespace is emitted when it does not exist yet, or when it already carries THIS release's name in
         meta.helm.sh/release-name (so the next render keeps it in the release). A namespace that exists and is not
         this release's -- made by hand, or by another release -- is left alone.
     THIS LOOKUP IS THE ONLY THING PREVENTING ADOPTION: core-provider applies the umbrella with TakeOwnership, so an
     emitted Namespace would take over an existing unannotated one. It is vacuous only under `helm template`
     (lookup disabled); any other lookup error fails the render, so it cannot silently mis-fire. */}}
{{- define "inst.namespaceEmittable" -}}
{{- $top := index . 0 -}}{{- $ns := index . 1 -}}{{- $done := index . 2 -}}
{{- $existing := lookup "v1" "Namespace" "" $ns -}}
{{- if and (not (hasKey $done $ns)) (or (not $existing) (eq (dig "metadata" "annotations" "meta.helm.sh/release-name" "" $existing) $top.Release.Name)) -}}true{{- end -}}
{{- end -}}

{{/* inst.featureEnabled -- is this FEATURE on? args: (list $top "<feature>").

     ONE NAME IS EFFECTIVE, NOT LITERAL: "accessRequests". features.accessRequests is only one way of
     switching access requests on; the other is componentValues.identity-lifecycle.accessRequest.enabled=true
     (how live clusters have it), and the identity-lifecycle chart reads THAT LEAF, so the leaf is the source of
     truth. Answering from the feature alone would make access-requests-page (requiresFeatures:
     [identityLifecycle, accessRequests]) vanish from a cluster that has access requests on through the leaf,
     and requiresFeatures on a pinned component DELETES it. So here the name is true when either way is on.
     The leaf that features.accessRequests itself writes (compositions.yaml, forceOrClear) reads the RAW
     feature, never this answer, so the two cannot feed each other. No other name is derived. */}}
{{- define "inst.featureEnabled" -}}
{{- $top := index . 0 -}}{{- $feat := index . 1 -}}
{{- if not $feat -}}true
{{- else if has $feat (splitList " " (include "inst.coreFeatures" .)) -}}true
{{- else if index $top.Values.features $feat -}}true
{{- else if and (eq $feat "accessRequests") (eq (toString ((include "inst.digSafe" (dict "from" (default dict $top.Values.componentValues) "path" (list "identity-lifecycle" "accessRequest" "enabled") "default" false) | fromJson).v)) "true") -}}true{{- end -}}
{{- end -}}

{{/* inst.agpKagentHop -- the two agentgateway-policies switches that name a kagent which may not be
     installed: kagent.enabled (the agent API route, the sub-agent routes, the policies and
     NetworkPolicies scoped to them) and uiTokenHop.enabled (the dashboard token hop). arg: the root
     context. Returns JSON {kagent: bool, hop: bool, kagentSet: bool, hopSet: bool}.

     With features.coreAgents off there is no kagent (kagent's pin `feature` is coreAgents), so both
     default to false and the chart renders routes to a component that isn't installed no more. With
     it on they default to true, which is today's behaviour. An explicit componentValues value wins
     in both directions (it is read from componentValues, which is why the old values.yaml seed
     `uiTokenHop.enabled: true` is gone: a seeded default cannot be told from an explicit one).
     The hop follows the EFFECTIVE kagent switch, so setting only kagent.enabled false does not trip
     the chart's own refusal; only an explicit hop true with kagent off remains, and the caller
     fails that with a message. */}}
{{- define "inst.agpKagentHop" -}}
{{- $top := . -}}
{{- $cv := default dict $top.Values.componentValues -}}
{{- $agents := eq (include "inst.featureEnabled" (list $top "coreAgents")) "true" -}}
{{- $kSet := hasKey (dig "agentgateway-policies" "kagent" dict $cv) "enabled" -}}
{{- $hSet := hasKey (dig "agentgateway-policies" "uiTokenHop" dict $cv) "enabled" -}}
{{- $k := $agents -}}
{{- if $kSet }}{{- $k = dig "agentgateway-policies" "kagent" "enabled" false $cv -}}{{- end -}}
{{- $h := $k -}}
{{- if $hSet }}{{- $h = dig "agentgateway-policies" "uiTokenHop" "enabled" false $cv -}}{{- end -}}
{{- dict "kagent" $k "hop" $h "kagentSet" $kSet "hopSet" $hSet | toJson -}}
{{- end -}}

{{/* inst.fillPath — set a nested key on a spec dict only if absent, creating intermediate maps.
     args: (dict "target" $spec "path" (list "a" "b") "value" X). Mutates `target`, renders
     nothing, so a componentValues override always wins over the injection. */}}
{{- define "inst.fillPath" -}}
{{- $m := .target -}}
{{- $path := .path -}}
{{- $value := .value -}}
{{- $leaf := last $path -}}
{{- range $seg := (initial $path) -}}
{{- $next := index $m $seg -}}
{{- if not (kindIs "map" $next) -}}
{{- $next = dict -}}
{{- $_ := set $m $seg $next -}}
{{- end -}}
{{- $m = $next -}}
{{- end -}}
{{- if not (hasKey $m $leaf) -}}{{- $_ := set $m $leaf $value -}}{{- end -}}
{{- end -}}

{{/* ---------------------------------------------------------------------------------------
     inst.agentikoMcpAuthMapping -- the agentiko-mcp-server delegation mapping (installer#1093).
     arg: the root context. Returns JSON {derive: bool, oidcConfig: string, audience: string}.

     derive is true only when the component's componentValues say auth.mode == exchange AND
     auth.mapping.create is not false (absent means true, the bridge chart's own default). Then
     both source leaves must be non-empty strings or the render FAILS naming the leaf. There is
     deliberately no fallback value anywhere in this helper.
     --------------------------------------------------------------------------------------- */}}
{{- define "inst.agentikoMcpAuthMapping" -}}
{{- $cvs := ($.Values.componentValues | default dict) -}}
{{- $mine := (index $cvs "agentiko-mcp-server" | default dict) -}}
{{- $mode := dig "auth" "mode" "" $mine -}}
{{- $create := dig "auth" "mapping" "create" true $mine -}}
{{- $out := dict "derive" false "oidcConfig" "" "audience" "" -}}
{{- if and (eq (toString $mode) "exchange") (ne (toString $create) "false") -}}
{{- $realm := (index $cvs "krateo-keycloak-realm" | default dict) -}}
{{- $name := dig "oidcConfig" "name" "" $realm -}}
{{- $aud := dig "mcp" "audience" "" $realm -}}
{{- if or (not (kindIs "string" $name)) (eq $name "") -}}
{{- fail "installer: agentiko-mcp-server runs auth.mode=exchange with auth.mapping.create enabled, so auth.mapping.oidcConfig is derived from componentValues.krateo-keycloak-realm.oidcConfig.name, and that leaf is unset or empty. Set it explicitly: there is deliberately no default, because a copied default drifts and a wrong value fails sign-in with a 401 while everything reports Ready." -}}
{{- end -}}
{{- if or (not (kindIs "string" $aud)) (eq $aud "") -}}
{{- fail "installer: agentiko-mcp-server runs auth.mode=exchange with auth.mapping.create enabled, so auth.mapping.subjectAudiences[0] is derived from componentValues.krateo-keycloak-realm.mcp.audience, and that leaf is unset or empty. Set it explicitly: there is deliberately no default, because a copied default drifts and a wrong value fails sign-in with a 401 while everything reports Ready." -}}
{{- end -}}
{{- $_ := set $out "derive" true -}}
{{- $_ := set $out "oidcConfig" $name -}}
{{- $_ := set $out "audience" $aud -}}
{{- end -}}
{{- $out | toJson -}}
{{- end -}}

{{/* ---------------------------------------------------------------------------------------
     inst.mcpEntryOauth -- agentgateway-policies' mcpEntry.oauth, DERIVED.
     The SIBLING of inst.agentikoMcpAuthMapping above (installer#1093): same hazard, other end of
     the same token. That one derives what the bridge EXCHANGES; this one derives what the gateway
     VALIDATES.
     arg: the root context. Returns JSON {derive, audience, issuer, jwksService, jwksPath}.

     derive is true only when componentValues.agentgateway-policies.mcpEntry.enabled is true AND
     mcpEntry.backend == "agentiko-mcp-server". ANY OTHER BACKEND DERIVES NOTHING: every cluster
     today takes the agp chart's own default `kagent` (krateo-057 sets only {enabled: true}, so its
     /mcp route still points at kagent-controller:8083), and those renders must stay byte-identical.

     Then every source must be a non-empty string or the render FAILS naming the leaf. There is
     deliberately no fallback value anywhere in this helper -- the same reason as
     inst.agentikoMcpAuthMapping above, and the same sentence: a copied default drifts, and a wrong
     issuer or audience fails sign-in with a 401 while everything reports Ready.

     THE FOUR SOURCES, and the one that is not what it looks like:

       audience      <- componentValues.krateo-keycloak-realm.mcp.audience
                        The SAME leaf inst.agentikoMcpAuthMapping reads for subjectAudiences[0]: the
                        realm mints the token, the gateway validates it. Two readers, one source.

       issuer        <- componentValues.keycloak.keycloak.hostname + "/realms/" + <realm>
                        hostname ALREADY CARRIES THE RELATIVE PATH, and relativePath must NOT be
                        appended to it. Measured on krateo-057: hostname is
                        `https://portal.krateo.dev/keycloak` while http.relativePath is `/keycloak`,
                        so composing both yields
                        `https://portal.krateo.dev/keycloak/keycloak/realms/krateo` -- a plausible
                        string that validates nothing. The schema says what the leaf is: "the
                        externally reachable base URL Keycloak issues tokens for".
                        krateo-keycloak-realm 0.7.2's pin note states the coupling the same way:
                        "the keycloak chart's hostname + /realms/krateo <-> mcpEntry.oauth.issuer,
                        BYTE FOR BYTE".
                        THE ISSUER IS THE SAME IN BOTH EXPOSURE MODES, and that is why it reads no
                        exposure.* value: the public URL is that ONE per-cluster leaf in host mode and
                        path mode alike, so there is no mode branch and no second way to compose it.
                        (exposure IS read further down, but only to scope the relativePath refusal --
                        it never feeds a derived string.)
                        THE UNSET CASE IS WHY IT FAILS RATHER THAN FALLING BACK: the keycloak chart's
                        own default for this leaf is the PLACEHOLDER `https://keycloak.example.com`
                        (chart 0.4.2, read from the chart). So an unset leaf does not mean "derive it
                        from somewhere else", it means Keycloak is advertising a hostname that
                        validates nothing -- and an issuer built from it would 401 every sign-in.
                        VERIFIED AGAINST GROUND TRUTH, not against a chart value. Keycloak's own
                        discovery document at
                        .../keycloak/realms/krateo/.well-known/openid-configuration reports
                        issuer   https://portal.krateo.dev/keycloak/realms/krateo
                        jwks_uri https://portal.krateo.dev/keycloak/realms/krateo/protocol/openid-connect/certs
                        and this helper reproduces both byte for byte from 057's leaves. The same
                        string also reaches Keycloak itself: the operator CR
                        keycloaks.k8s.keycloak.org/keycloak carries spec.hostname.hostname and the
                        pod carries KC_HOSTNAME, both byte-identical to this leaf.

     A SIXTEENTH COUPLING, KNOWN AND DELIBERATELY NOT FIXED HERE.
     componentValues.krateo-keycloak-realm.oidcConfig.keycloakUrl is a SECOND hand-written copy of
     componentValues.keycloak.keycloak.hostname -- on krateo-057 both read
     `https://portal.krateo.dev/keycloak`. They agree today and NOTHING enforces that they keep
     agreeing. It belongs to the value-couplings work, not here: deriving it as well would widen this
     change from one component's oauth block into the realm's own config.

       jwks.service  <- the `keycloak` component pin's svcMatch
                        THE DECLARED SOURCE, by this repo's own definition of the field.
                        component-pins.yaml line 451 states it as a negative, on a component that has
                        none: "No svcMatch: that is for browser-facing components (HTTPRoutes, peer
                        URLs, derived hostnames)." A JWKS service name is a derived hostname, so this
                        is the field for it rather than one borrowed for the purpose, and
                        `keycloak.svcMatch = keycloak-service` is its declared value. Two gate
                        scripts already consume svcMatch as the authority for a component's Service
                        (check-platform-routes.py, check-intake-route.py), as does inst.svcname.

                        THE ALTERNATIVE, AND WHY MEASUREMENT COULD NOT DECIDE BETWEEN THEM. The other
                        candidate was the Keycloak OPERATOR's naming convention -- it calls the
                        Service `<Keycloak CR name>-service`, and that CR name comes from
                        componentValues.keycloak.keycloak.name. On krateo-057 the Service
                        `keycloak-service` does carry an ownerReference to Keycloak/keycloak
                        (k8s.keycloak.org/v2beta1, managed-by keycloak-operator). But the two
                        derivations produce the SAME STRING on every cluster reachable from here,
                        because every Keycloak CR is named `keycloak` (checked on krateo-057 and
                        krateo-demo). Two derivations that agree on every observable case cannot be
                        separated by observation, so this choice is reasoned, NOT measured -- a
                        uniform population refutes nothing.
                        svcMatch WINS ON FAILURE MODE: it is declared in this repo, so it changes only
                        by a visible edit to a file under review here, while the operator convention
                        would break SILENTLY on an upstream rename that nothing in this repo can see.
                        DO NOT "SIMPLIFY" THIS TO keycloak.keycloak.name + "-service". It would look
                        equivalent on every cluster you could test it on, and that is precisely the
                        problem.
                        jwks.port is NOT derived: Keycloak serves http on 8080 (and management on
                        9000) and the agp chart's own default jwks.port is already 8080, so there is
                        nothing to reconcile.

       jwks.path     <- componentValues.keycloak.keycloak.http.relativePath
                        + "/realms/" + <realm> + "/protocol/openid-connect/certs"
                        An IN-CLUSTER path on that Service, so this one uses relativePath and NOT
                        the hostname. inst.kogUrls composes its two URLs from the same leaf the same
                        way.
                        REQUIRED IN PATH MODE ONLY, and that gate is the whole subtlety. An EMPTY
                        relativePath FAILS the render when exposure.type=Gateway AND
                        exposure.gatewayMode=path -- the SAME condition under which
                        inst.platformRoutes' keycloakRealm derivation fires its own refusal for this
                        leaf, so the two agree about when the prefix is mandatory.
                        WHY PATH MODE MAKES IT MANDATORY, measured in-cluster on krateo-057:
                        /keycloak/realms/krateo/protocol/openid-connect/certs answers 200 while the
                        same path without /keycloak answers 404. A JWKS path missing the prefix is
                        fetched from nowhere -- the 401-while-Ready failure again.
                        WHY IT IS NOT MANDATORY OTHERWISE, and this is the correction that matters:
                        the keycloak chart's OWN default for http.relativePath is "" (chart 0.4.2),
                        i.e. Keycloak served at the ROOT, which is a legitimate shape on a host-mode
                        cluster where Keycloak has its own subdomain. There "" is a VALID VALUE and
                        not a missing one, and the derivation already handles it correctly, producing
                        /realms/<realm>/protocol/openid-connect/certs. Refusing it unconditionally
                        would refuse a working configuration, so the refusal is scoped to the mode
                        that actually needs the prefix.

       <realm>       <- componentValues.krateo-keycloak-realm.realm.name
                        REQUIRED, deliberately UNLIKE inst.platformRoutes, which falls back to
                        "krateo" for the route prefix. That asymmetry is the point: a wrong prefix
                        404s where somebody notices, while a wrong realm inside an issuer is the
                        401-while-everything-reports-Ready failure this helper exists to prevent.

     trimSuffix "/" on hostname: its schema carries NO pattern, so `https://host/keycloak/` is
     expressible and would compose `...//realms/...`, a prefix that can never match. relativePath's
     schema pattern already refuses a trailing slash; it is trimmed anyway for the same reason
     inst.kogUrls trims it -- a value written before that pattern existed, which a schema cannot
     repair retroactively.

     THE GATE IS componentValues-ONLY, not features.agentGateway, and unlike inst.platformRoutes
     that is safe here. platformRoutes had to check enablement first because its derivation was
     keyed on a PIN FIELD (gatewayPathsFrom), so it fired for every cluster carrying that pin
     whether or not the component was installed. These two keys are an explicit operator opt-in that
     does nothing at all unless agentgateway-policies is installed, so no cluster that has not asked
     for this backend can reach the failure.
     --------------------------------------------------------------------------------------- */}}
{{- define "inst.mcpEntryOauth" -}}
{{- $cvs := ($.Values.componentValues | default dict) -}}
{{- $mine := (index $cvs "agentgateway-policies" | default dict) -}}
{{- $enabled := dig "mcpEntry" "enabled" false $mine -}}
{{- $backend := dig "mcpEntry" "backend" "" $mine -}}
{{- $out := dict "derive" false "audience" "" "issuer" "" "jwksService" "" "jwksPath" "" -}}
{{- if and (eq (toString $enabled) "true") (eq (toString $backend) "agentiko-mcp-server") -}}
{{- $kc := (index $cvs "keycloak" | default dict) -}}
{{- $rcv := (index $cvs "krateo-keycloak-realm" | default dict) -}}
{{- $aud := dig "mcp" "audience" "" $rcv -}}
{{- $realm := dig "realm" "name" "" $rcv -}}
{{- $host := trimSuffix "/" (toString (dig "keycloak" "hostname" "" $kc)) -}}
{{- $rel := trimSuffix "/" (toString (dig "keycloak" "http" "relativePath" "" $kc)) -}}
{{- $svc := "" -}}
{{- range $kcomp := (include "inst.componentsYaml" $ | fromYaml).components -}}
{{- if eq (toString $kcomp.name) "keycloak" -}}{{- $svc = (toString ($kcomp.svcMatch | default "")) -}}{{- end -}}
{{- end -}}
{{- if or (not (kindIs "string" $aud)) (eq (toString $aud) "") -}}
{{- fail "installer: agentgateway-policies runs mcpEntry.enabled with mcpEntry.backend=agentiko-mcp-server, so mcpEntry.oauth.audience is derived from componentValues.krateo-keycloak-realm.mcp.audience, and that leaf is unset or empty. Set it explicitly: there is deliberately no default, because a copied default drifts and a wrong value fails sign-in with a 401 while everything reports Ready." -}}
{{- end -}}
{{- if eq $host "" -}}
{{- fail "installer: agentgateway-policies runs mcpEntry.enabled with mcpEntry.backend=agentiko-mcp-server, so mcpEntry.oauth.issuer is derived from componentValues.keycloak.keycloak.hostname, and that leaf is unset or empty. Set it explicitly: there is deliberately no default, because a copied default drifts and a wrong value fails sign-in with a 401 while everything reports Ready." -}}
{{- end -}}
{{- if or (not (kindIs "string" $realm)) (eq (toString $realm) "") -}}
{{- fail "installer: agentgateway-policies runs mcpEntry.enabled with mcpEntry.backend=agentiko-mcp-server, so mcpEntry.oauth.issuer and mcpEntry.oauth.jwks.path are derived from componentValues.krateo-keycloak-realm.realm.name, and that leaf is unset or empty. Set it explicitly: there is deliberately no default, because a copied default drifts and a wrong value fails sign-in with a 401 while everything reports Ready." -}}
{{- end -}}
{{- if eq $svc "" -}}
{{- fail "installer: agentgateway-policies runs mcpEntry.enabled with mcpEntry.backend=agentiko-mcp-server, so mcpEntry.oauth.jwks.service is derived from the `keycloak` component pin's svcMatch in chart/files/component-pins.yaml, and that field is unset or empty. Set it explicitly: there is deliberately no default, because a copied default drifts and a wrong value fails sign-in with a 401 while everything reports Ready." -}}
{{- end -}}
{{/* PATH MODE ONLY -- the same compound condition compositions.yaml calls $gwPathMode, so this
     refusal fires exactly where inst.platformRoutes' keycloakRealm refusal does. In host mode an
     empty relativePath means Keycloak is served at the ROOT, which is valid and derives correctly.
     READ THROUGH `dig` RATHER THAN .Values.exposure.type, unlike compositions.yaml:63 which can
     assume the umbrella's own values.yaml. This helper is also exercised DIRECTLY by a probe chart
     built from _helpers.tpl alone (the shape check-kog-urls and check-platform-routes use), and an
     unguarded deref is a nil-pointer panic there -- which would make the instrument unusable rather
     than report a wrong value. Semantically identical on the real chart, where exposure always
     exists. */}}
{{- $exp := ($.Values.exposure | default dict) -}}
{{- $pathMode := and (eq (toString (dig "type" "" $exp)) "Gateway") (eq (toString (dig "gatewayMode" "host" $exp)) "path") -}}
{{- if and $pathMode (eq $rel "") -}}
{{- fail "installer: agentgateway-policies runs mcpEntry.enabled with mcpEntry.backend=agentiko-mcp-server on a gatewayMode=path cluster, so mcpEntry.oauth.jwks.path is derived from componentValues.keycloak.keycloak.http.relativePath, and that leaf is unset or empty. Measured on krateo-057: /keycloak/realms/<realm>/protocol/openid-connect/certs answers 200 while the same path without the prefix answers 404, so a JWKS path built without it is fetched from nowhere. Set it explicitly (e.g. /keycloak, no trailing slash): there is deliberately no default, because a copied default drifts and a wrong value fails sign-in with a 401 while everything reports Ready." -}}
{{- end -}}
{{- $_ := set $out "derive" true -}}
{{- $_ := set $out "audience" (toString $aud) -}}
{{- $_ := set $out "issuer" (printf "%s/realms/%s" $host (toString $realm)) -}}
{{- $_ := set $out "jwksService" $svc -}}
{{- $_ := set $out "jwksPath" (printf "%s/realms/%s/protocol/openid-connect/certs" $rel (toString $realm)) -}}
{{- end -}}
{{- $out | toJson -}}
{{- end -}}

{{/* inst.agreePath — set a nested key to a DERIVED value, but FAIL if the target already carries a
     DIFFERENT one. args: (dict "target" $spec "path" (list "a" "b") "value" X "leaf" "<dotted name
     for the message>"). Mutates `target`, renders nothing.

     THE THIRD MEMBER OF THE fillPath/forcePath FAMILY, and the posture chosen for the derived
     mcpEntry.oauth leaves. fillPath lets a hand-written value win SILENTLY; forcePath overwrites one
     SILENTLY. Both leave two sources of truth for a value whose entire purpose is that two charts
     agree byte for byte, and both hide the moment they stop agreeing.

     AN EQUAL HAND-WRITTEN VALUE PASSES. A cluster already carrying the right string is not broken
     and must not be refused -- so the failure is about DISAGREEMENT, not about the key being
     present, and a CR that pins the value it would have been given keeps rendering.

     Compared with toString: these leaves are strings, and a YAML scalar that parses to one is the
     same string the component chart will read. */}}
{{- define "inst.agreePath" -}}
{{- $m := .target -}}
{{- $path := .path -}}
{{- $value := .value -}}
{{- $leaf := last $path -}}
{{- range $seg := (initial $path) -}}
{{- $next := index $m $seg -}}
{{- if not (kindIs "map" $next) -}}
{{- $next = dict -}}
{{- $_ := set $m $seg $next -}}
{{- end -}}
{{- $m = $next -}}
{{- end -}}
{{- if hasKey $m $leaf -}}
{{- if ne (toString (index $m $leaf)) (toString $value) -}}
{{- fail (printf "installer: componentValues.%s is set to %q but the installer derives %q from the keycloak and krateo-keycloak-realm componentValues. A hand-written value that DISAGREES with the derivation is REFUSED rather than silently preferred either way: this string has to match the realm byte for byte on both sides, and two sources of truth is how one of them drifts and sign-in starts failing with a 401 while everything reports Ready. Remove the override to take the derived value, or correct the source leaf it is derived from." .leaf (index $m $leaf) $value) -}}
{{- end -}}
{{- else -}}
{{- $_ := set $m $leaf $value -}}
{{- end -}}
{{- end -}}

{{/* inst.forcePath — like inst.fillPath but ALWAYS overwrites the leaf, even if already present.
     args: same as inst.fillPath. Use only where a componentValues override cannot be trusted to
     mean what it says: a boolean whose own schema declares a default reads identically whether a
     user deliberately set it or a sibling override (e.g. cors.allowOrigins) merely dragged the
     rest of that object's schema defaults — including this leaf — into existence. Fill-if-absent
     silently loses that race, so the flag never leaves its schema default. */}}
{{- define "inst.forcePath" -}}
{{- $m := .target -}}
{{- $path := .path -}}
{{- $value := .value -}}
{{- $leaf := last $path -}}
{{- range $seg := (initial $path) -}}
{{- $next := index $m $seg -}}
{{- if not (kindIs "map" $next) -}}
{{- $next = dict -}}
{{- $_ := set $m $seg $next -}}
{{- end -}}
{{- $m = $next -}}
{{- end -}}
{{- $_ := set $m $leaf $value -}}
{{- end -}}

{{/* inst.forceOrClear — the SYMMETRIC form of inst.forcePath, for a leaf a FEATURE writes.
     args: (dict "target" $spec "path" (list "a" "b") "value" X "on" <bool>)
       on  truthy -> exactly inst.forcePath (the leaf is set to X, authoritative over componentValues)
       on  falsy  -> the leaf is set to an EXPLICIT NULL

     WHY. The component CRs rendered here reach the cluster through a 3-way JSON merge patch
     (original = the previous release manifest, target = this render, current = live). A key that is
     merely ABSENT from the target is deleted only if the ORIGINAL carried it, so a leaf a feature
     once forced and a later render omits is PRESERVED whenever that history is not there to diff
     against -- measured on krateo-057: IncidentAgent still carried repoSearch.graph.enabled=true with
     features.repoGraph false and the server side correctly absent. An explicit null is the only
     thing that deletes unconditionally (RFC 7386), so "feature off" must WRITE one, not merely stop
     writing. Verified with k8s.io/apimachinery jsonmergepatch.CreateThreeWayJSONMergePatch:
       omitted, key not in original -> {}                      (stranded key survives)
       explicit null, not in original -> {"...":null}          (stranded key deleted)
       explicit null, live key absent -> {}                    (steady state: no churn)

     THE ON AND OFF ARMS ARE ONE CALL SITE so they cannot drift apart: a guard that wrote the leaf
     under `if` and forgot the `else` is exactly the one-way flag this helper exists to prevent, and
     .github/scripts/check-feature-symmetry.py refuses a bare inst.forcePath under a feature guard.

     A null LOSES to a componentValues override of the same leaf (sprig `merge` fills a nil
     destination from the source), so an operator who deliberately sets the leaf by hand keeps it;
     only an installer-written value is undone. The apiserver prunes a null for a non-nullable CRD
     field before defaulting, so the component chart's own default then applies. */}}
{{- define "inst.forceOrClear" -}}
{{- if .on -}}
{{- include "inst.forcePath" (dict "target" .target "path" .path "value" .value) -}}
{{- else -}}
{{- include "inst.forcePath" (dict "target" .target "path" .path "value" nil) -}}
{{- end -}}
{{- end -}}

{{/* Does the component's generated CRD exist AND serve this component's version yet?
     args: (list "Kind" "version")
     Version-aware: core-provider derives the served apiVersion from the chart version
     ("0.1.1" -> "v0-1-1"). On a component version bump the Kind already exists but the
     new served version lags until core-provider regenerates the CRD; a typed lookup of
     the not-yet-served apiVersion is a HARD ERROR. Checking spec.versions[].served for
     the exact version makes both Pass B emission and readiness checks tolerate that
     transient (treat as "not ready yet") instead of failing the whole render. */}}
{{- define "inst.crdExists" -}}
{{- $kind := index . 0 -}}{{- $ver := index . 1 -}}{{- $allCRDs := index . 2 -}}
{{- $want := printf "v%s" ($ver | toString | replace "." "-") -}}
{{- $found := "" -}}
{{/* $allCRDs is the cluster's CRD list, looked up ONCE by the caller and threaded through here — see
     the head of definitions.yaml / compositions.yaml. Ranging it in-memory (instead of a fresh
     apiextensions LIST per call) turns the gating from O(components x all-CRDs LISTs) into a single
     LIST; on a full cluster (121 CRDs, 42 large widget schemas) that cut the umbrella render from ~55s
     (which blew the cdc<->chart-inspector timeout) to a few seconds (D9, 2026-07-08). */}}
{{- range $allCRDs -}}
{{- if and (eq .spec.group "composition.krateo.io") (eq .spec.names.kind $kind) -}}
{{- range .spec.versions -}}{{- if and (eq .name $want) .served -}}{{- $found = "true" -}}{{- end -}}{{- end -}}
{{- end -}}
{{- end -}}
{{- $found -}}
{{- end -}}

{{/* Is a peer Composition Ready=True? args: (list $ "Kind" "name" "version")
     Guarded: a typed lookup of a Kind whose CRD is not yet registered is a HARD ERROR
     in chart-inspector (server-side), unlike client-side `helm template` which returns
     empty. So short-circuit via inst.crdExists (an apiextensions lookup, always valid)
     before doing the typed Composition lookup. */}}
{{/* inst.readyFromConditions — the ONE place this chart decides whether a dep counts as ready.
     args: (list <conditions list>). Returns "true" or "".

     Split out of inst.ready so it can be TESTED: inst.ready has to `lookup` the live object,
     and `helm template` disables lookup, so the decision was previously unverifiable except
     against a cluster. Shipping a gate nobody can exercise is how the version that only
     accepted "True" went unexamined for as long as it did.

     READY, or HONESTLY UNKNOWN. A dep satisfies this gate when Ready is True, OR when it is
     Unknown for the specific reason that the cdc evaluated NONE of its managed children
     (core-provider#165). Those are different claims and only the first means "healthy":
     ZeroEvidence means "we do not know", and a dependant must not be blocked forever on
     ignorance that is a steady state rather than a transient.

     ZeroEvidence DOES NOT MEAN "the composition has no children", and this comment used to
     imply that it did. Corrected 2026-11-04 against core-provider's source (childhealth.go:155):
     a composition that genuinely manages nothing takes the PRESENT-AND-EMPTY branch and reports
     Ready=True / reason=Available. It never reaches ZeroEvidence. So the justification for this
     arm is NOT "no children, nothing to converge to".

     ZeroEvidence is emitted for TWO different situations, and only one of them justifies this arm:

       1. status.managed was NEVER RECORDED (`!found`). A DEFECT -- core-provider#326: absent
          inventory means no drift is reported, so Observe says up-to-date, so Update never runs,
          and Update is the only writer of status.managed. Self-perpetuating.
       2. The children ARE recorded and NONE of them publish readiness this controller can read
          (unevaluated+unreadable == total, total > 0). Legitimate, permanent, #165's case: a
          blueprint whose children are all custom resources with vocabularies only their own
          authors know never becomes interpretable.

     THIS ARM IS RIGHT FOR (2) AND WRONG FOR (1), and (1) is live. Measured on 2026-11-04:
     krateo-057 has 7 of 85 compositions with no status.managed key at all, every one of them
     reporting Unknown/ZeroEvidence with a deployed helm release and digest != managedDigest --
     agentgateway-policies, observability-page, portal-agents, alerts-page, blueprints-page,
     builders-page, config-refs-mcp-server. krateo-demo has 0 of 43, with observability-page at
     the SAME chart version publishing 75 managed children there. So it is not the chart: those
     seven are passing this gate on the strength of a bug's output, and their dependants are being
     emitted on that basis.

     DELIBERATELY NOT CHANGED. Refusing ZeroEvidence today would gate real dependants -- the 8
     below -- on a condition no operator can clear, which is the same trap pointed the other way.
     The fix is a SECOND reason word so a consumer can tell (1) from (2), by exactly the argument
     that separated ChildrenForbidden from NotObserved. DECIDED 2026-12-06 for ChildrenForbidden
     itself (krateo-platformops/core-provider#851: a defect, not a transient, so it is refused);
     the second ZeroEvidence word is still open, and when it exists meaning (1) must NOT pass and
     this arm keeps meaning (2) only.

     KEYED ON `reason`, NEVER ON MESSAGE TEXT. The caveat message is prose and will be
     reworded; a gate reading prose breaks silently when it is.

     AND NEVER ON `Unknown` ALONE. A genuinely converging child also reports Unknown, and
     that one MUST block — it is the transient this gate exists to wait for. Accepting bare
     Unknown would turn every mid-creation dep into "ready" and let dependants render against
     children that do not exist yet.

     WHY THE CONSUMER GOES FIRST. 8 components dep on model-configs (installer-agent,
     krateo-autopilot, incident-agent, authn-agent, snowplow-agent, frontend-agent,
     clickstack-agent, core-provider-agent), and model-configs is one of exactly two
     compositions on krateo-057 at 100% unevaluated children. So the moment the cdc starts
     emitting Unknown, those 8 are gated unless this already accepts it. Landing it first is
     a no-op until then: a reason nothing emits is never matched. */}}
{{- define "inst.readyFromConditions" -}}
{{- $conds := index . 0 -}}
{{- $r := "" -}}
{{/* SYNCED=TRUE IS REQUIRED TOO, and the reason is that the Ready REASON cannot carry it.
     A PAUSED composition reports Ready=True with reason ReconcilePaused and Synced=False: it was
     healthy when it was paused and nothing is maintaining that state now, so it must not satisfy a
     dependency gate -- a dependant would be emitted against a component that is not converging and
     will not.
     A reason-based rule CANNOT express this. unstructured-runtime declares two constants,
     ReasonReconcilePausedReady and ReasonReconcilePaused, whose string VALUE is the same
     "ReconcilePaused", written on Ready and on Synced respectively. So the reason is ambiguous by
     construction and distinguishing the two cases requires reading the condition TYPE anyway.
     Synced is the typed condition that says it once.
     BLAST RADIUS, measured across 166 live composition instances on three clusters before this
     changed: exactly ONE object is newly withheld -- acme-feedback-controller on 057, which is the
     paused one this exists to catch. The 9 Unknown/ZeroEvidence instances are unaffected because
     their Synced is already True, and the one False/Creating instance was already withheld. */}}
{{- $synced := "" -}}
{{- range $conds -}}
{{- if eq (.type | toString) "Synced" -}}
{{- if eq (.status | toString) "True" -}}{{- $synced = "true" -}}{{- end -}}
{{- end -}}
{{- end -}}
{{- range $conds -}}
{{- if eq (.type | toString) "Ready" -}}
{{- $s := .status | toString -}}
{{- if eq $s "True" -}}{{- $r = "true" -}}
{{- else if and (eq $s "Unknown") (eq (.reason | toString) "ZeroEvidence") -}}{{- $r = "true" -}}
{{/* ChildrenForbidden (core-provider#318) is deliberately NOT accepted here. It means the cdc's
     ServiceAccount was refused a child read: a DEFECT in the RBAC core-provider generates, not a
     transient. Decided 2026-12-06 by the project owner, krateo-platformops/core-provider#851.
     Propagation lag has its OWN reason (GrantNotSettled), so no later pass ever clears a
     ChildrenForbidden and a gate should stop on it rather than pass it. It was accepted here until
     then, on the argument that a 403 is a steady state; that argument held, but the conclusion
     (let the dependant through) did not -- a steady defect is a reason to stop.
     Blast radius when removed: 0 of 90 and 0 of 59 CompositionDefinitions on the two clusters
     measured, 0 compositions in composition.krateo.io, 0 events -- nothing read it, so stricter
     wedges nothing today. ZeroEvidence above is unchanged. */}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- if ne $synced "true" -}}{{- $r = "" -}}{{- end -}}
{{- $r -}}
{{- end -}}

{{/* inst.compNamespace — the namespace a component's Composition INSTANCE lives in.
     args: (list $top $pinNamespace)   -> the pin's `namespace` if set, else namespaces.krateo.
     ONE definition, read by inst.ready and inst.compositionExistsAny, because compositions.yaml emits
     `namespace: {{ $c.namespace | default namespaces.krateo }}` and the two lookups must agree with it
     and with each other. inst.compositionExistsAny was fixed alone in #1034 and inst.ready kept its
     own hardcoded namespaces.krateo, so a `deps` entry naming a namespace-pinned component
     (cert-manager, kyverno) never read Ready (#1867). */}}
{{- define "inst.compNamespace" -}}
{{- $top := index . 0 -}}{{- $ns := index . 1 -}}
{{- if $ns -}}{{- $ns -}}{{- else -}}{{- $top.Values.namespaces.krateo -}}{{- end -}}
{{- end -}}

{{/* inst.compositionNamespace -- the namespace a component's COMPOSITION lives in. args: (list $top "<component>" $pinNamespace).
     Usually the same as inst.compNamespace. The one exception: with namespaces.assistants set, kagent's composition is in that
     namespace while its CompositionDefinition, registry secret and reader roles stay where the pin puts them. EVERY reader of a
     composition's namespace goes through here: the composition and its extra instances, inst.ready,
     inst.compositionExistsAny and inst.emitTag. */}}
{{- define "inst.compositionNamespace" -}}
{{- $top := index . 0 -}}{{- $name := toString (index . 1) -}}{{- $ns := index . 2 -}}
{{- $a := "" -}}{{- if eq $name "kagent" -}}{{- $a = include "inst.assistantsNamespace" $top -}}{{- end -}}
{{- if $a -}}{{- $a -}}{{- else -}}{{- include "inst.compNamespace" (list $top $ns) -}}{{- end -}}
{{- end -}}

{{/* inst.namespaceThere -- "true" if a component's namespace is there. Asked BEFORE a composition is looked for in it: the controller gives
     itself a Role wherever this chart reads an object by name, and in a namespace that does not exist that fails, for the whole Installer.
     It happens to a component with a namespace of its own whose definition is still served while the namespace is gone, or not yet made.
     args: (list $ "namespace") */}}
{{- define "inst.namespaceThere" -}}
{{- $top := index . 0 -}}{{- $ns := index . 1 -}}
{{- if or (eq $ns $top.Values.namespaces.krateo) (eq $ns $top.Release.Namespace) (lookup "v1" "Namespace" "" $ns) -}}true{{- end -}}
{{- end -}}

{{- define "inst.ready" -}}
{{- $top := index . 0 -}}{{- $kind := index . 1 -}}{{- $name := index . 2 -}}{{- $ver := index . 3 -}}{{- $allCRDs := index . 4 -}}{{- $nsArg := "" -}}{{- if gt (len .) 5 -}}{{- $nsArg = index . 5 -}}{{- end -}}{{- $ns := include "inst.compositionNamespace" (list $top $name $nsArg) -}}
{{- $r := "" -}}
{{/* Ask at ANY SERVED tag, not at $ver (#477, the last pinned-version site). A dep may
     legitimately live at an older served tag across a bump -- inst.emitDecision keeps it there on
     purpose -- so a lookup keyed on the PINNED version misses an object that exists and reports a
     healthy dep as not-Ready. That is absorbed by the $exists escape for a dependant that already
     exists, so the cost is a FRESH dependant held back for the length of the bump rather than
     anything deleted. Still wrong, and the last place in the chart that derived a version instead
     of reading what the cluster serves. */}}
{{- $found := "" -}}
{{- range $t := splitList " " (include "inst.servedTags" (list $kind $allCRDs)) -}}
{{- if and (not $found) $t -}}
{{- $o := dict -}}{{- if (eq (include "inst.namespaceThere" (list $top $ns)) "true") -}}{{- $o = lookup (printf "composition.krateo.io/%s" $t) $kind $ns $name -}}{{- end -}}
{{- if $o -}}
{{- $found = "true" -}}
{{/* nil-guard: a freshly-created dep CR can exist with .status still nil (controller hasn't
     written it yet). $o.status.conditions would then panic ("nil pointer evaluating
     interface {}.conditions") and chart-inspector returns 500, wedging the umbrella mid-chain.
     Coalesce .status to an empty dict so a status-less dep cleanly reads as not-ready. */}}
{{- $st := $o.status | default dict -}}
{{- $r = include "inst.readyFromConditions" (list ($st.conditions | default list)) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- $r -}}
{{- end -}}

{{/* Are all of a component's deps Ready? args: (list $ $deps $components) */}}
{{- define "inst.depsReady" -}}
{{- $top := index . 0 -}}{{- $deps := index . 1 -}}{{- $comps := index . 2 -}}{{- $allCRDs := index . 3 -}}
{{- $all := "true" -}}
{{- range $d := $deps -}}
  {{- $kind := "" -}}{{- $ver := "" -}}{{- $dcomp := dict -}}
  {{- range $c := $comps -}}{{- if eq $c.name $d -}}{{- $kind = $c.kind -}}{{- $ver = $c.version -}}{{- $dcomp = $c -}}{{- end -}}{{- end -}}
  {{- if and (eq (include "inst.compEnabled" (list $top $dcomp)) "true") (ne (include "inst.steppedAside" (list $top $dcomp $allCRDs)) "true") -}}
  {{- if ne (include "inst.ready" (list $top $kind $d $ver $allCRDs $dcomp.namespace)) "true" -}}{{- $all = "" -}}{{- end -}}
  {{- end -}}
{{- end -}}
{{- $all -}}
{{- end -}}

{{/* HARD-REQUIREMENT gate — args: (list (list "group.example.io" ...) $allCRDs)
     Returns "true" if EVERY listed API GROUP has at least one served CRD in the cluster, "" if any
     is missing. An empty or absent `requiresApiGroups:` is vacuously "true".

     WHY IT EXISTS (installer 0.3.474 broke krateo-demo). builder-gate was pinned `feature: portal`
     with `deps: [portal, kagent]`. On krateo-demo — portal ON, coreAgents OFF — it was emitted
     anyway and chart-inspector 500'd on every reconcile:
       no matches for kind "RemoteMCPServer" in version "kagent.dev/v1alpha2"
       ensure CRDs are installed first
     `deps` cannot prevent that: inst.depsReady SKIPS a dep whose own feature is disabled (the
     readiness check sits INSIDE `if inst.featureEnabled $dep.feature`). That is correct for an
     OPTIONAL dep but makes `deps` an ORDERING constraint and nothing more.

     WHY THE UNIT IS AN API GROUP AND NOT A COMPONENT NAME — measured, not assumed. The first draft
     of this gate required the NAMED COMPONENT's composition to be Ready. krateo-demo refutes that
     design: it runs `ingress: false`, so the installer's cert-manager component is absent, yet SIX
     cert-manager.io CRDs are served there from a hand-install, and clickhouse-operator and
     mongodb-operator (which render cert-manager.io objects) are both Ready=Available. A
     component-keyed requirement would have SUPPRESSED two working compositions. What a chart needs
     is the KIND to be renderable, and any provider of that group satisfies it — installer-managed
     or not. So this asks the cluster what is served, which is the question that actually decides
     whether chart-inspector can render.

     PASS B ONLY, deliberately. Pass A registers the CompositionDefinition, which makes core-provider
     pull the chart and run crdgen; it never renders the chart with values, so it cannot produce the
     500. Gating Pass A would also make CD emission lookup-dependent for all 67 components, changing
     bring-up ordering fleet-wide and narrowing check-feature-render.py, which covers the CD layer
     precisely because `helm template` disables lookup.

     NO DRAIN BRANCH, unlike feature-OFF. A feature going off is an orderly teardown, so
     inst.dependentsGone keeps the component alive until its dependents leave. A missing API group is
     not orderly: continuing to emit buys an endless chart-inspector 500 rather than a graceful
     drain, which is the failure this gate exists to stop. So it suppresses at once. */}}
{{- define "inst.requiresApiGroups" -}}
{{- $groups := index . 0 -}}{{- $allCRDs := index . 1 -}}
{{- $all := "true" -}}
{{- range $g := $groups -}}
  {{- $found := "" -}}
  {{- range $crd := $allCRDs -}}
    {{- if eq $crd.spec.group $g -}}
      {{- range $crd.spec.versions -}}{{- if .served -}}{{- $found = "true" -}}{{- end -}}{{- end -}}
    {{- end -}}
  {{- end -}}
  {{- if not $found -}}{{- $all = "" -}}{{- end -}}
{{- end -}}
{{- $all -}}
{{- end -}}

{{/* HARD-REQUIREMENT gate, PER CRD -- args: (list (list "plural.group.example.io" ...) $allCRDs)
     The per-kind sibling of inst.requiresApiGroups. Returns "true" if EVERY listed CRD (by its full
     name, <plural>.<group>) exists in the cluster AND serves at least one version, "" if any does
     not. An empty or absent `requiresKinds:` is vacuously "true".

     WHY A GROUP IS NOT ENOUGH. `requiresApiGroups` passes as soon as ONE served CRD of the group
     exists. When another controller generates a group's CRDs ASYNCHRONOUSLY, older kinds of the same
     group are already served while the kind a component renders is not, so the group gate passes
     and chart-inspector fails on the missing kind. This names the kind.

     Same placement and same semantics as the group gate: ANDed OUTSIDE the $exists escape, Pass B
     only, no drain branch (see inst.requiresApiGroups). */}}
{{- define "inst.requiresKinds" -}}
{{- $kinds := index . 0 -}}{{- $allCRDs := index . 1 -}}
{{- if include "inst.unmetKinds" (list $kinds $allCRDs) -}}{{- else -}}true{{- end -}}
{{- end -}}

{{/* inst.heldForValue -- is this component held back because a value it cannot work without is not set? args: (list $top $c $allCRDs)
     Returns the reason in words, or "" (not held). One component today: demo-pricing.

     demo-pricing shares features.showback with showback and needs two settings of its own:
       - `demo-pricing.priceSet` or `demo-pricing.priceList`: its chart is private and REFUSES to render without one, so
         emitted without either it needs a private pull and can never render;
       - `showback.compositionShowback.enabled`: showback installs the PriceList kind only then, and demo-pricing renders a PriceList.
     Either way the Installer would never report Ready. The installer does not switch compositionShowback on itself: it brings
     controllers, rights and admission policies, which is the user's decision.

     IT PREVENTS CREATION AND REMOVES NOTHING THAT EXISTS: while a demo-pricing composition exists, at any served version and
     Ready or not, it is not held, whatever the two settings say. So a running demo-pricing is never lost to this condition, and
     taking a value away keeps the composition and what it installed. A CompositionDefinition that never had a composition is no
     longer rendered. registerOnly entries are never held. */}}
{{- define "inst.heldForValue" -}}
{{- $top := index . 0 -}}{{- $c := index . 1 -}}{{- $allCRDs := index . 2 -}}
{{- /* An assistant whose chart cannot do without a server (inst.toolServerRefs, `withhold`). As below: it prevents creation and
       removes nothing that exists. */ -}}
{{- if not $c.registerOnly -}}
{{- $missing := include "inst.missingServer" (list $top (toString $c.name)) -}}
{{- if and $missing (ne (include "inst.compositionExistsAny" (list $top $c.kind $c.name $allCRDs $c.namespace)) "true") -}}
{{- printf "withheld: %s cannot work without %s, which is not installed here (registerOnly, or its feature is off)" $c.name $missing -}}
{{- end -}}
{{- end -}}
{{- if and (eq (toString $c.name) "demo-pricing") (not $c.registerOnly) -}}
{{- $values := default dict $top.Values.componentValues -}}
{{- $v := default dict (index $values "demo-pricing") -}}
{{- $priced := or (index $v "priceSet") (index $v "priceList") -}}
{{- $cs := default dict (index (default dict (index $values "showback")) "compositionShowback") -}}
{{- $kind := eq (toString (index $cs "enabled")) "true" -}}
{{- if not (and $priced $kind) -}}
{{- if ne (include "inst.compositionExistsAny" (list $top $c.kind $c.name $allCRDs $c.namespace)) "true" -}}
{{- if not $priced -}}
{{- print "withheld: componentValues.demo-pricing.priceSet is not set (nor componentValues.demo-pricing.priceList), and the chart refuses to render without one of them. Set priceSet to the name of one of the chart's price sets; pulling the chart also needs a registryAuth entry for its private repository. showback itself does not need this component." -}}
{{- if not $kind -}}
{{- print " componentValues.showback.compositionShowback.enabled must be true as well: without it the cluster has no PriceList kind." -}}
{{- end -}}
{{- else -}}
{{- print "withheld: componentValues.showback.compositionShowback.enabled is not true, so the cluster has no PriceList kind. demo-pricing renders a PriceList; set it to true to install the component. The installer does not switch it on itself, because it also brings controllers, rights and admission policies. showback itself does not need this component." -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/* THE EMISSION DECISION, in ONE place. args: (list $ $component $components $allCRDs)
     Returns the apiVersion TAG to emit the component at, or "" to withhold it. Callers render iff
     the result is non-empty and MUST use the returned tag as the emitted apiVersion.

     It is one helper because it was three expressions. compositions.yaml held the live gate,
     withheld-components.yaml held a SECOND copy of it for reporting, and inst.withheldReason
     re-derived a third answer to explain the outcome. While every copy was keyed on the pinned
     version they agreed by accident. #477 changed the live gate to resolve the emit tag to one the
     cluster actually SERVES -- and the copies did not change, so at the bump instant the reporter
     now calls "withheld" the very component the gate emits. Two gates cannot be kept in step by
     care; the duplication is the defect. Hence: one decision, three readers.

     registerOnly (catalog) blueprints are excluded by the CALLER (they are registered but never
     auto-emitted), so this helper is never asked about them. */}}
{{- define "inst.emitDecision" -}}
{{- $top := index . 0 -}}{{- $c := index . 1 -}}{{- $comps := index . 2 -}}{{- $allCRDs := index . 3 -}}
{{- $emit := include "inst.emitTag" (list $top $c.kind $c.name $c.version $allCRDs $c.namespace) -}}
{{- if $emit -}}
{{- if eq (include "inst.compEnabled" (list $top $c)) "true" -}}
{{/* HARD API-group requirements are ANDed OUTSIDE the $exists escape on purpose: that escape rides
     out a momentary depsReady flap without pruning a live workload, but a missing API GROUP is not a
     flap -- chart-inspector cannot render the chart at all, so emitting anyway buys an endless 500. */}}
{{- if and (eq (include "inst.requiresApiGroups" (list $c.requiresApiGroups $allCRDs)) "true") (eq (include "inst.requiresKinds" (list $c.requiresKinds $allCRDs)) "true") (ne (include "inst.steppedAside" (list $top $c $allCRDs)) "true") (not (include "inst.heldForValue" (list $top $c $allCRDs))) -}}
{{- $deps := include "inst.depsReady" (list $top $c.deps $comps $allCRDs) -}}
{{- $exists := include "inst.compositionExistsAny" (list $top $c.kind $c.name $allCRDs $c.namespace) -}}
{{- if or (eq $deps "true") (eq $exists "true") -}}{{- $emit -}}{{- end -}}
{{- end -}}
{{- else -}}
{{/* feature OFF -> reverse-dependency DRAIN: keep emitting until every component that deps on this
     one is gone, so teardown is leaves-first and never deletes this component (or the CRDs its
     release ships) out from under a still-present dependent. */}}
{{- if ne (include "inst.dependentsGone" (list $top $c.name $comps $allCRDs)) "true" -}}{{- $emit -}}{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/* Reverse-dependency TEARDOWN gate — the mirror of inst.depsReady. args: (list $ "componentName" $components)
     Returns "true" if NO still-present Composition depends on <componentName> (so it is safe to stop
     rendering it and let the cdc delete it). Returns "" while ANY dependent's Composition still exists,
     so a feature-disabled component stays RENDERED (alive) until its dependents drain. This makes teardown
     reverse-topological (leaves first): a component — and the CRDs its helm release ships — is never deleted
     out from under a still-present dependent, so there are no orphaned CRs, no helm release stuck
     "uninstalling", and no CompositionDefinition delete deadlock. Guarded by inst.crdExists before the typed
     lookup (an unserved Kind is a hard error in chart-inspector), exactly like inst.ready. */}}
{{- define "inst.dependentsGone" -}}
{{- $top := index . 0 -}}{{- $name := index . 1 -}}{{- $comps := index . 2 -}}{{- $allCRDs := index . 3 -}}
{{- $gone := "true" -}}
{{- $isAgent := "" -}}
{{- range $c := $comps -}}{{- if and (eq $c.name $name) $c.agent -}}{{- $isAgent = "true" -}}{{- end -}}{{- end -}}
{{- range $c := $comps -}}
  {{- if and (has $name ($c.deps | default list)) (not (and $c.orchestrator (eq $isAgent "true"))) -}}
    {{/* Ask about the dependent at the tag it is actually SERVED at, not at its pinned version
         (#477 follow-on). The pinned form was correct while a composition could only exist at its
         pinned GVK. inst.emitTag now deliberately keeps a live composition at an OLDER served tag
         across a bump, so a lookup at the PINNED version MISSES an object that exists, $gone stays
         "true", and the draining component is deleted WHILE A DEPENDENT IS STILL THERE -- the
         exact outcome this helper exists to prevent, reintroduced by the fix for the other one. */}}
    {{- if eq (include "inst.compositionExistsAny" (list $top $c.kind $c.name $allCRDs $c.namespace)) "true" -}}{{- $gone = "" -}}{{- end -}}
  {{- end -}}
{{- end -}}
{{- $gone -}}
{{- end -}}

{{/* Does a component's OWN Composition CR currently exist? args: (list $ "Kind" "name" "version")
     The typed lookup is safe because inst.emitTag only ever returns a SERVED tag (an unserved Kind
     is a hard error in chart-inspector), so no unserved GVK is ever looked up.
     Used by Pass A (definitions.yaml) to keep a CompositionDefinition registered while its component
     is still present/draining — so the generated CRD OUTLIVES the Composition it serves and is never
     GC'd out from under a still-draining component (the Pass-A counterpart to inst.dependentsGone). */}}
{{- define "inst.compositionExists" -}}
{{- $top := index . 0 -}}{{- $kind := index . 1 -}}{{- $name := index . 2 -}}{{- $ver := index . 3 -}}{{- $allCRDs := index . 4 -}}
{{- $ns := index . 5 -}}
{{/* Keyed on the tag the instance is actually SERVED at, not on $ver (#477 follow-on). This helper
     answers "is this component still present?" for definitions.yaml, which uses it to keep a
     CompositionDefinition REGISTERED while the component drains. A pinned-version lookup misses a
     live CR that inst.emitTag is holding at an older served tag, so the definition would be
     deregistered and the generated CRD GC'd out from under the live composition -- the orphaned-CR
     outcome this helper was added to prevent. */}}
{{- include "inst.compositionExistsAny" (list $top $kind $name $allCRDs $ns) -}}
{{- end -}}

{{/* External IP of a browser-facing component's LoadBalancer Service. args: (list $ "svcNameSubstring")
     The component's underlying Service is named after its Helm release (e.g. authn-<hash>), so we
     match on a stable substring and return the assigned ingress IP — "" until the cloud LB is ready.
     This is the reconcile-time resolution the values.yaml exposure model documents: each reconcile
     re-runs the lookup, so the frontend config fills in as soon as the peer IPs are assigned. */}}
{{- define "inst.lbip" -}}
{{- $top := index . 0 -}}{{- $sub := index . 1 -}}{{- $ip := "" -}}
{{- range (lookup "v1" "Service" $top.Values.namespaces.krateo "").items -}}
{{- if and (eq (.spec.type | toString) "LoadBalancer") (contains $sub .metadata.name) -}}
{{- $lb := (.status | default dict).loadBalancer | default dict -}}
{{- range ($lb.ingress | default list) -}}{{- if .ip -}}{{- $ip = .ip -}}{{- end -}}{{- end -}}
{{- end -}}
{{- end -}}
{{- $ip -}}
{{- end -}}

{{/*
inst.nodeip — a browser-reachable Node IP for NodePort exposure. Prefers an ExternalIP
(public), else falls back to the first InternalIP. "" if the cluster advertises neither (the
caller then omits the key and the next reconcile retries). */}}
{{- /* inst.nodeip — the browser-reachable node IP for NodePort exposure, read from the
       `krateo-nodeip` ConfigMap that the bootstrap resolves once (see self-bootstrap.yaml). We read
       a NAMESPACE ConfigMap here rather than a cluster `lookup "v1" "Node"` on purpose: the umbrella
       is rendered by the per-version `installers-v<ver>` render SA, and a cluster Node list needs a
       cluster grant that every version migration's FRESH SA lacks (wedging the render with
       `nodes is forbidden`). A namespace ConfigMap is always readable by that SA, so the node IP
       survives version migrations with no per-version cluster RBAC. Returns "" if the ConfigMap is
       absent (older bootstrap / not yet resolved) — the caller then omits the key and the next
       reconcile fills it, same graceful-degradation as the pending-LB path. */}}
{{- define "inst.nodeip" -}}
{{- $top := index . 0 -}}
{{- $cm := lookup "v1" "ConfigMap" $top.Values.namespaces.krateo "krateo-nodeip" -}}
{{- $data := (($cm | default dict).data | default dict) -}}
{{- $ext := $data.externalIP | default "" -}}
{{- $int := $data.internalIP | default "" -}}
{{- if $ext -}}{{ $ext }}{{- else -}}{{ $int }}{{- end -}}
{{- end -}}

{{/*
inst.peerurl — a peer component's BROWSER-reachable base URL, resolved from its Service per the
exposure model (values.yaml `exposure.type`), so a consumer's spec.config.<KEY> points at an
address the browser can actually reach — for LoadBalancer AND NodePort alike:
  - LoadBalancer -> http://<lb-ingress-ip|hostname>:<eport>  (eport = shared exposure.port, passed in)
  - NodePort     -> http://<node-ip>:<nodePort>              (nodePort read off the Service)
The Service is matched on a stable name substring ($svcMatch), narrowed to the exposed type.
Returns "" until the external address exists (LB IP still pending / no node IP) — the caller omits
the key so the frontend keeps its default and the next reconcile fills it. A STATIC operator
override (a real external hostname) is handled by the caller and wins over this; this helper only
covers the two auto-exposed modes. */}}
{{- define "inst.peerurl" -}}
{{- $top := index . 0 -}}{{- $sub := index . 1 -}}{{- $eport := index . 2 -}}{{- $url := "" -}}
{{- range (lookup "v1" "Service" $top.Values.namespaces.krateo "").items -}}
{{- if contains $sub .metadata.name -}}
{{- $t := .spec.type | toString -}}
{{- if eq $t "LoadBalancer" -}}
{{- $lb := (.status | default dict).loadBalancer | default dict -}}
{{- range ($lb.ingress | default list) -}}
{{- $addr := .ip | default .hostname -}}
{{- if $addr -}}{{- $url = printf "http://%s:%v" $addr $eport -}}{{- end -}}
{{- end -}}
{{- else if eq $t "NodePort" -}}
{{- $np := "" -}}
{{- range .spec.ports -}}{{- if .nodePort -}}{{- $np = .nodePort -}}{{- end -}}{{- end -}}
{{- $nip := include "inst.nodeip" (list $top) -}}
{{- if and $nip $np -}}{{- $url = printf "http://%s:%v" $nip $np -}}{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- $url -}}
{{- end -}}

{{/* inst.keycloakAnnouncedHost -- the host of componentValues.keycloak.keycloak.hostname, lower case, without
     scheme, port or path; "" when unset. args: $top. */}}
{{- define "inst.keycloakAnnouncedHost" -}}
{{- $raw := toString (dig "keycloak" "hostname" "" (index (.Values.componentValues | default dict) "keycloak" | default dict)) -}}
{{- regexReplaceAll ":[0-9]+$" (regexReplaceAll "[/?#].*$" (regexReplaceAll "^[A-Za-z][A-Za-z0-9+.-]*://" (trim $raw) "") "") "" | lower -}}
{{- end -}}

{{/* inst.keycloakFollowedHost -- the announced host when the Keycloak route may take it, else "". args: $top.
     Only exposure.type=Gateway in host mode. In path mode Keycloak lives under a path of the platform host, and a
     route for that host without a path would take the portal's traffic. The same holds in host mode for a host
     another component is routed on. An IP address or a bare label is not a valid HTTPRoute hostname and would
     fail the whole apply. */}}
{{- define "inst.keycloakFollowedHost" -}}
{{- $top := . -}}
{{- $x := $top.Values.exposure -}}
{{- $host := include "inst.keycloakAnnouncedHost" $top -}}
{{- if and (eq (toString $x.type) "Gateway") (ne (toString ($x.gatewayMode | default "host")) "path") (regexMatch "^([a-z0-9]([-a-z0-9]*[a-z0-9])?\\.)+[a-z]([-a-z0-9]*[a-z0-9])?$" $host) -}}
{{- $shared := false -}}
{{- range $c := (include "inst.componentsYaml" $top | fromYaml).components -}}
{{- if and (ne $c.name "keycloak") (eq (include "inst.isExposed" (list $top $c)) "true") -}}
{{- $other := index ($x.hosts | default dict) $c.name -}}
{{- if and (not $other) $x.baseDomain -}}{{- $other = printf "%s.%s" ($c.svcMatch | default $c.name) $x.baseDomain -}}{{- end -}}
{{- if eq (lower (toString ($other | default ""))) $host -}}{{- $shared = true -}}{{- end -}}
{{- end -}}
{{- end -}}
{{- if not $shared -}}{{- $host -}}{{- end -}}
{{- end -}}
{{- end -}}

{{/* inst.keycloakRouteNote -- the krateo-withheld-report line when Keycloak's route and the address it announces
     differ, else "". No address in the text. args: (list $top $components). */}}
{{- define "inst.keycloakRouteNote" -}}
{{- $top := index . 0 -}}{{- $x := $top.Values.exposure -}}
{{- if and (eq (toString $x.type) "Gateway") (ne (toString ($x.gatewayMode | default "host")) "path") -}}
{{- $announced := include "inst.keycloakAnnouncedHost" $top -}}
{{- range $c := index . 1 -}}
{{- if and $announced (eq $c.name "keycloak") (eq (include "inst.isExposed" (list $top $c)) "true") -}}
{{- $route := include "inst.hostname" (list $top $c) -}}
{{- if and $route (ne (lower $route) $announced) -}}
{{- if index ($x.hosts | default dict) "keycloak" -}}
exposure.hosts.keycloak and componentValues.keycloak.keycloak.hostname name different hosts: Keycloak's route and the address Keycloak announces differ, and sign-in only works if something in front of the platform connects the two
{{- else -}}
the route was not moved to the host of componentValues.keycloak.keycloak.hostname (another component is routed there, or it is not a DNS name), so Keycloak's route and the address Keycloak announces differ, and sign-in only works if something in front of the platform connects the two; exposure.hosts.keycloak sets the route's host
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/* inst.serviceDeskAddressNote -- the krateo-withheld-report line when the service desk is on and an address it
     needs is not set, else "". The installer has no preset Zendesk address. Never a failed render: zendesk-kog
     refuses its own render, and this says which key to set. args: (list $top $components). */}}
{{- define "inst.serviceDeskAddressNote" -}}
{{- $top := index . 0 -}}
{{- $on := false -}}
{{- range $c := index . 1 -}}
{{- if and (eq $c.name "zendesk-kog") (eq (include "inst.compEnabled" (list $top $c)) "true") -}}{{- $on = true -}}{{- end -}}
{{- end -}}
{{- if $on -}}
{{- $cv := $top.Values.componentValues | default dict -}}
{{- $missing := list -}}
{{- if not (((get $cv "zendesk-kog" | default dict).zendesk | default dict).baseUrl) -}}
{{- $missing = append $missing "componentValues.zendesk-kog.zendesk.baseUrl" -}}
{{- end -}}
{{- $orgs := get $cv "zendesk-organisations" | default dict -}}
{{- $rotating := false -}}
{{- range $o := $orgs.organisations -}}{{- if $o.tokenRotation -}}{{- $rotating = true -}}{{- end -}}{{- end -}}
{{- if and $rotating (not ($orgs.zendesk | default dict).baseUrl) -}}
{{- $missing = append $missing "componentValues.zendesk-organisations.zendesk.baseUrl" -}}
{{- end -}}
{{- if $missing -}}
the service desk is on and has no Zendesk address, so it cannot work: set {{ join " and " $missing }} to your own instance, e.g. https://your-company.zendesk.com
{{- end -}}
{{- end -}}
{{- end -}}

{{/* inst.hostname — the external hostname for an exposed component under exposure.type=Gateway.
     args: (list $top $component). Returns exposure.hosts[<component-name>] if set, else the
     derived <svcMatch>.<baseDomain> when baseDomain is set, else "" (route/URL omitted).
     KEYCLOAK ONLY: with no exposure.hosts.keycloak, the route follows the host Keycloak announces
     (componentValues.keycloak.keycloak.hostname), see inst.keycloakFollowedHost. An explicit
     exposure.hosts.keycloak always wins; a disagreement is REPORTED (inst.keycloakRouteNote), never a
     `fail`: a fail in a composition render freezes the whole platform, and a proxy in front can make
     the two names intended. */}}
{{- define "inst.hostname" -}}
{{- $top := index . 0 -}}{{- $c := index . 1 -}}
{{- $override := index ($top.Values.exposure.hosts | default dict) $c.name -}}
{{- $followed := "" -}}
{{- if and (not $override) (eq (toString $c.name) "keycloak") -}}{{- $followed = include "inst.keycloakFollowedHost" $top -}}{{- end -}}
{{- if $override -}}{{- $override -}}
{{- else if $followed -}}{{- $followed -}}
{{- else if $top.Values.exposure.baseDomain -}}{{- printf "%s.%s" ($c.svcMatch | default $c.name) $top.Values.exposure.baseDomain -}}
{{- end -}}
{{- end -}}

{{/* inst.isExposed — THE single definition of "this component is browser-exposed through the
     Gateway". args: (list $top $c). "true" or "". Both httproutes.yaml (one HTTPRoute per exposed
     component) and edge.yaml (one listener + one certificate SAN per exposed component) call it, so
     the route set and the listener/SAN set cannot drift apart -- a route with no listener is
     installer#1542. Do NOT restate this predicate anywhere; call it.
     `edgeInternalOnly` (pin key, default absent/false) opts a component OUT of that shared
     definition: it withholds the HTTPRoute AND the listener AND the SAN together. It is read HERE
     and nowhere else on purpose -- reading it only in inst.edgeHosts would drop the listener but
     keep the route, which is installer#1542 again. It is a pin key, not a name test, so any
     future internal-only component sets a key instead of adding use-case source.
     The request form is left out while it has its own route on the portal's host: inst.intakeOwnRoute. */}}
{{- define "inst.isExposed" -}}
{{- $top := index . 0 -}}{{- $c := index . 1 -}}
{{- $ownRoute := and (eq (toString $c.gatewayPathsFrom) "accessRequestIntake") (eq (include "inst.intakeOwnRoute" $top) "true") -}}
{{- if and $c.expose (not $c.edgeInternalOnly) (not $c.registerOnly) (not $ownRoute) (eq (include "inst.compEnabled" (list $top $c)) "true") -}}true{{- end -}}
{{- end -}}

{{/* inst.intakeOwnRoute -- "true" when the request form has its own route on the portal's host, else "". args: $top.
     In host mode identity-lifecycle renders that route itself (accessRequest.intake.route.enabled), so a second host
     for the same Service would only publish the form twice. Path mode, or no route of its own: "". */}}
{{- define "inst.intakeOwnRoute" -}}
{{- $x := .Values.exposure -}}
{{- $il := get (.Values.componentValues | default dict) "identity-lifecycle" | default dict -}}
{{- $intake := ($il.accessRequest | default dict).intake | default dict -}}
{{- if and (eq (toString $x.type) "Gateway") (ne (toString ($x.gatewayMode | default "host")) "path") (eq (toString $intake.enabled) "true") (eq (toString ($intake.route | default dict).enabled) "true") -}}true{{- end -}}
{{- end -}}

{{/* inst.edgeHosts — YAML `hosts:` list of {name, host} for every exposed component that has a
     hostname (exposure.hosts[name] or <svcMatch>.<baseDomain>). args: $top. Same set and same
     inst.hostname derivation httproutes.yaml uses. Deliberately does NOT depend on the backend
     Service existing yet (httproutes skips a route until its Service appears; a listener/SAN that
     flapped with Service readiness would re-issue the certificate). */}}
{{- define "inst.edgeHosts" -}}
{{- $top := . -}}
{{- $out := list -}}
{{- range $c := (include "inst.componentsYaml" $top | fromYaml).components -}}
{{- if eq (include "inst.isExposed" (list $top $c)) "true" -}}
{{- $host := include "inst.hostname" (list $top $c) -}}
{{- if $host -}}{{- $out = append $out (dict "name" $c.name "host" $host) -}}{{- end -}}
{{- end -}}
{{- end -}}
{{- dict "hosts" $out | toYaml -}}
{{- end -}}

{{/* inst.isForeignOwned — "true" when a LIVE object is owned by someone other than this release, else
     "". args: (dict "obj" <live object or empty dict> "rel" <this release name>). Ownership is read
     from THREE signals, because it does not always live in the Helm annotation: a controller (e.g.
     a cert-manager shim) owns its objects through an ownerReference plus a managed-by label and
     leaves meta.helm.sh/release-name absent.
       1. meta.helm.sh/release-name present and != this release;
       2. metadata.ownerReferences non-empty;
       3. app.kubernetes.io/managed-by present and != Helm.
     An object with none of these is unowned and stays adoptable (TakeOwnership: true); one carrying
     only OUR release name is ours. Used by edge.yaml for the Gateway and the Certificate. */}}
{{- define "inst.isForeignOwned" -}}
{{- $obj := .obj | default dict -}}
{{- $rel := dig "metadata" "annotations" "meta.helm.sh/release-name" "" $obj -}}
{{- $mgr := dig "metadata" "labels" "app.kubernetes.io/managed-by" "" $obj -}}
{{- $refs := dig "metadata" "ownerReferences" (list) $obj -}}
{{- if or (and $rel (ne $rel $.rel)) $refs (and $mgr (ne $mgr "Helm")) -}}true{{- end -}}
{{- end -}}

{{/* inst.externalDnsEffective — the external-dns settings the component will actually run with, as JSON
     (policy, domainFilters, txtOwnerId). args: $top. ONE derivation, read by BOTH the passthrough in
     compositions.yaml and the guard in feature-dependencies.yaml, so the guard judges exactly what is rendered.
     Precedence mirrors the render: the top-level `externalDns` block is forced onto the component and
     `merge` keeps the destination, so a NON-EMPTY top-level value wins; an empty one is filled from
     componentValues['external-dns']['external-dns']. domainFilters, when still empty after both, is derived
     from exposure.baseDomain (the zone every per-component hostname lives under, see inst.hostname). There is
     NO fallback past that: an empty result is left empty so the guard can refuse it. */}}
{{- define "inst.externalDnsEffective" -}}
{{- $top := . -}}
{{- $x := $top.Values.externalDns | default dict -}}
{{- $cv := dig "external-dns" "external-dns" dict ($top.Values.componentValues | default dict) -}}
{{- $policy := $x.policy | default (get $cv "policy") | default "sync" -}}
{{- $owner := $x.txtOwnerId | default (get $cv "txtOwnerId") | default "" -}}
{{- $filters := $x.domainFilters | default (get $cv "domainFilters") | default list -}}
{{- if and (not $filters) $top.Values.exposure.baseDomain -}}{{- $filters = list $top.Values.exposure.baseDomain -}}{{- end -}}
{{- dict "policy" $policy "txtOwnerId" $owner "domainFilters" $filters | toJson -}}
{{- end -}}

{{/* inst.svcname — the EXACT name of the live Service backing a peer, for an HTTPRoute backendRef.
     args: (list $top $svcMatch). Prefers an exact name match, else the first contains-match
     (mirrors inst.peerurl). "" until the Service exists (route emitted next reconcile). Needs the
     services read the chart already grants the cdc SA (installers-lbip-services, self-bootstrap.yaml). */}}
{{- define "inst.svcname" -}}
{{- $top := index . 0 -}}{{- $sub := index . 1 -}}{{- $exact := "" -}}{{- $contains := "" -}}
{{- range (lookup "v1" "Service" $top.Values.namespaces.krateo "").items -}}
{{- if eq .metadata.name $sub -}}{{- $exact = .metadata.name -}}
{{- else if and (not $contains) (contains $sub .metadata.name) -}}{{- $contains = .metadata.name -}}{{- end -}}
{{- end -}}
{{- $exact | default $contains -}}
{{- end -}}

{{/*
inst.componentsYaml — the chart-managed component pin list, sourced from
files/component-pins.yaml (NOT .Values), so it is CHART CONTENT immune to
`helm upgrade --reuse-values`. A chart bump therefore always propagates its component
version/repo/dep pins on upgrade. Callers pass the ROOT context ($) so .Files is available and
parse the result:
    {{- $components := (include "inst.componentsYaml" $ | fromYaml).components -}}

PERMIT UPDATE — per-component `version` override from the Installer CR:
Each component's `version` may be overridden by the Installer CR's spec.components[].version
(= .Values.components here), matched by name. This lets an operator bump a live component version
by patching the Installer CR — the override flows through BOTH Pass A (definitions.yaml ->
CompositionDefinition spec.chart.version) AND Pass B (compositions.yaml -> the instance apiVersion
via inst.apiVersion), so the CD and its composition instance move in LOCKSTEP (no served-version
skew). When the CR does not set a component's version, the baked file version is used — so a chart
bump still propagates its pins and the set stays immune to `--reuse-values`. Only `version` is
overridable; all other pin fields (kind/chart/deps/tier/feature/exposure) remain chart content.
*/}}
{{/* inst.keycloakQueriesNamespace -- componentValues.keycloak-config-kog.snowplow.restActionsNamespace when it is set and is not the
     platform's own namespace, else "". It belongs to keycloak-config-kog alone: a namespace that another component of the Installer
     uses, or one of Kubernetes itself, is refused. args: the top context. */}}
{{- define "inst.keycloakQueriesNamespace" -}}
{{- $ns := toString (dig "keycloak-config-kog" "snowplow" "restActionsNamespace" "" (default dict .Values.componentValues)) -}}
{{- if and $ns (ne $ns .Values.namespaces.krateo) -}}
{{- $key := "componentValues.keycloak-config-kog.snowplow.restActionsNamespace" -}}
{{- if hasPrefix "kube-" $ns -}}
{{- fail (printf "%s is %q: namespaces that begin with kube- belong to Kubernetes. Name a namespace that only keycloak-config-kog uses." $key $ns) -}}
{{- end -}}
{{- $used := dict "openstack-system" "openstack-capabilities" -}}
{{- with include "inst.assistantsNamespace" . -}}{{- $_ := set $used . "the assistants (namespaces.assistants)" -}}{{- end -}}
{{- range $c := (include "inst.componentsYaml" . | fromYaml).components -}}
{{- if $c.namespace -}}{{- $_ := set $used (toString $c.namespace) (toString $c.name) -}}{{- end -}}
{{- end -}}
{{- if hasKey $used $ns -}}
{{- fail (printf "%s is %q, which is the namespace of %s. Name a namespace that only keycloak-config-kog uses." $key $ns (index $used $ns)) -}}
{{- end -}}
{{- $ns -}}
{{- end -}}
{{- end -}}

{{/* inst.assistantsNamespace -- namespaces.assistants when it is set AND differs from namespaces.krateo, else "". args: the top context. */}}
{{- define "inst.assistantsNamespace" -}}
{{- $a := .Values.namespaces.assistants | default "" -}}
{{- if and $a (ne $a .Values.namespaces.krateo) -}}{{- $a -}}{{- end -}}
{{- end -}}

{{- define "inst.componentsYaml" -}}
{{/* READS THE GENERATED DATA-ONLY COPY, NOT THE ANNOTATED ONE. files/component-pins.yaml is
     97.6% comment prose (722,800 of 740,859 bytes) and is .helmignore'd, because helm embeds the
     whole chart in its release record and a release Secret's data may not exceed 1 MiB DECODED.
     krateo-057 hit that: revision 546 sat at 1,047,684 bytes, 892 from the ceiling, and 547 was
     refused with `Secret "sh.helm.release.v1.installer.v547" is invalid: data: Too long`.
     Excluding the annotated file takes the archive from 519,968 to 246,583 bytes (-52.6%).
     THE TRAP THIS CREATES, and why check-pins-min-in-sync exists: edit a pin in the annotated
     file, forget to regenerate this one, and the chart silently renders the OLD pin while the
     repo shows the new one. That gate is a hard failure for exactly that case.
     Regenerate with: python3 hack/strip-pin-comments.py chart/files/component-pins.yaml \
                        -o chart/files/component-pins.min.yaml */}}
{{- $file := .Files.Get "files/component-pins.min.yaml" | fromYaml -}}
{{- $components := ($file.components | default list) -}}
{{/* Index the chart-pinned component names. */}}
{{- $known := dict -}}
{{- range $c := $components -}}{{- $_ := set $known (toString $c.name) true -}}{{- end -}}
{{- $exposed := dict -}}
{{- range $c := $components -}}{{- if $c.expose -}}{{- $_ := set $exposed (toString $c.name) true -}}{{- end -}}{{- end -}}
{{/* RETIRED-NAMES allowlist (files/retired-components.yaml, installer#144 Landmine 1):
     a live Installer CR ships its FULL spec.components list wholesale on every upgrade
     (self-bootstrap.yaml), so a name whose pin was DELETED when its feature was retired
     still arrives here via .Values.components for at least one more reconcile. Such a
     name is neither pinned nor a legitimate append — index it so the append branch below
     can SKIP it (not fatal, not registered) while the typo-guard stays intact for every
     truly-unknown name. Future retirements just append the name to that file. */}}
{{- $retiredFile := .Files.Get "files/retired-components.yaml" | fromYaml -}}
{{- $retired := dict -}}
{{- range $n := ($retiredFile.retired | default list) -}}{{- $_ := set $retired (toString $n) true -}}{{- end -}}
{{/* .Values.components entries do one of two things, matched by name:
       - name IS a pinned component  -> override the whitelisted fields version / registerOnly / tier
         on that live component. `version` bumps its chart; `registerOnly: true` demotes it to
         registered-but-not-installed (Pass A registers the CD, Pass B suppresses the Composition) —
         the way a nested/multi-tenant child opts OUT of a pinned component it should not run (e.g.
         otel-collector-daemonset, whose node-level telemetry + hostPorts don't belong in a child on
         shared nodes; installer#38). `tier` re-groups it (e.g. -> catalog). `repo`/`chart` re-source it
         (see below). kind/deps stay NOT overridable (they'd break resolution). Footgun: do NOT registerOnly a component that
         others `deps` on — its dependents then never see it Ready and stall.
       `repo` (and `chart`, the artifact name in the URL) re-SOURCE the component (installer#84: let a
       user pull a component from a different registry — e.g. Docker Hub vs ghcr — so the source need not
       be equal for all). Safe to override because they change only WHERE/WHAT-PATH the chart is pulled
       from, not the component's identity (kind/deps stay; the CompositionDefinition/Composition name stays
       the component name), and `repo` threads through everywhere the effective repo is read: the CD chart
       URL (definitions.yaml), the chart-pull credentials (inst.chartExtras matches registries[] by repo),
       and the derived image-pull secret (inst.imagePullAuths). A PRIVATE override source needs a matching
       registryAuth.registries[] entry (repo == the override) for its pull credential; a public one needs
       nothing. IMPORTANT: use registries[] mode for a re-source to a DIFFERENT registry — in GLOBAL mode
       (registries[] empty, enabled) the single credential is presented to EVERY pull, so it would hand
       your ociRepo token to the override registry (fine when both are the same host with a cross-org
       token, e.g. ghcr; wrong for a genuinely different registry). `kind`/`deps` stay NOT overridable
       (those WOULD break resolution/identity — the CRD kind is crdgen'd from the chart at build time, so
       the override target must host the SAME chart+version the pin names, or Pass B never sees it Ready).
       - name is NOT pinned          -> APPEND it as a new component. This is how a CMP (tier-b)
         adds catalog blueprints (registerOnly + tier: catalog, e.g. openstack) via values while
         the base installer stays use-case-agnostic — it ships no such blueprint by default. */}}
{{- $ov := dict -}}
{{- $extra := list -}}
{{- range $o := (.Values.components | default list) -}}
{{- if and (kindIs "map" $o) (hasKey $o "name") -}}
{{- if hasKey $known (toString $o.name) -}}
{{/* PIN-OWNED KEYS ON A PINNED COMPONENT ARE IGNORED HERE, not refused, and not merged.
     `namespace` and `readerGroups` are decided by the pins file. This branch handles
     .Values.components, which is the OVERRIDE layer -- and because the self-bootstrap writes the
     EFFECTIVE components list into the Installer CR, and the CR's spec.components arrives here as
     .Values.components on the next render, a pin-owned key reaches this branch BY DESIGN one pass
     after any chart that sets it. It is not an operator's override at all; it is the chart's own
     value coming home.

     WHY NOT `fail`, which is what this did until 2026-11-18. A fail here does not reject a bad
     input -- it FREEZES THE CLUSTER. Measured on krateo-057 at 00:15:30Z rolling 0.3.674: the
     bootstrap post-upgrade hook patched the CR with the new pins (kyverno gained
     namespace: kyverno, a value present only in 0.3.674), THEN chart-inspector rendered and hit
     this fail, answering HTTP 500. ChartRenderable went False/InspectorUnavailable, RBACComplete
     Unknown/NotEvaluated, and no configuration change could apply. 96 releases stayed deployed and
     158 deployments stayed ready -- frozen, not damaged -- but `helm rollback` could NOT clear it,
     because the value was in the CR by then and EVERY chart carrying the fail refuses it. Only a
     hand edit of the CR unfroze it.

     WHY NOT COMPARE AGAINST THE PIN, which was my first fix. The acmp session found the flaw: an
     echo passes only while the pin and the CR AGREE, so the day the pins file CHANGES a namespace,
     every cluster's CR still holds the previous echo -- now a "different" value -- and every
     cluster freezes again, with the same unclearable rollback. That turns the guard into a trap
     for the pins file's own changes, which is worse than the bug it fixes.

     THE PROPERTY IS STILL HELD, and held more strongly than by refusing. The pins file is the ONLY
     source of a pinned component's namespace: this branch copies `namespace` into neither $fields
     nor the override map, so whatever the CR says is discarded and the pin always wins. A cluster
     therefore CANNOT decide a component lives somewhere else -- an attempt is inert rather than
     fatal, which is the same guarantee without a cluster-wide outage as its enforcement mechanism.
     And it is not silent: withheld-components.yaml reports what was not emitted, and the write-back
     no longer carries these keys at all (see inst.componentsPatchList).

     An APPENDED registerOnly blueprint is unaffected -- it takes the else branch below, where
     namespace/readerGroups are passed through whole, because for those the CR IS the only source. */}}{{/* upgradePolicy IS AN OVERRIDE, UNLIKE namespace. It was declared in values.schema.json but absent
     from this list, so a value set on a PINNED component was dropped here without a word -- the
     schema advertised a key the merge discarded. namespace is excluded because it decides WHERE a
     definition lives and the pins file must be its only source; upgradePolicy decides only whether
     existing instances migrate, which is per-cluster operator intent, so the CR is its right source.
     upgradeToVersion is the same kind of key (it is what triggers that migration under Manual), so it
     is listed for the same reason: left out, an override on a pinned component is dropped silently.
     pool is per-cluster intent too: it moves a definition into a shared cdc, which a small cluster
     needs to fit its memory requests. Sizing stays in core-provider.cdc.pool.
     scaleToZero is per-cluster intent for the same reason: a small cluster idles controllers whose
     blueprint has no compositions. It is a boolean and false is a real value (it turns it off). */}}
{{- $fields := dict -}}
{{- range $k := (list "version" "registerOnly" "tier" "repo" "chart" "upgradePolicy" "upgradeToVersion" "pool" "scaleToZero") -}}
{{- if hasKey $o $k -}}{{- $_ := set $fields $k (index $o $k) -}}{{- end -}}
{{- end -}}
{{/* expose can only be taken AWAY, and only from a component the pins file exposes: after this merge `expose: false` means exactly
     "switched off on this installation". true is the pin's own value coming back from the CR, or a wish the installer can't meet
     (the component has no public Service); that one is listed by inst.ignoredPinOwnedOverrides. */}}
{{- if and (hasKey $exposed (toString $o.name)) (hasKey $o "expose") (eq (toString $o.expose) "false") -}}{{- $_ := set $fields "expose" false -}}{{- end -}}
{{/* requiresApiGroups / requiresKinds are TIGHTEN-ONLY: a value is UNIONED with the pin's list when
     the override is applied below, never substituted, so a values file can add a requirement and can
     never remove one (an empty, null or absent value leaves the pin's list intact). They are kept
     out of $fields for that reason and carried in their own map. */}}
{{- $tight := dict -}}
{{- range $k := (list "requiresApiGroups" "requiresKinds") -}}
{{- if and (hasKey $o $k) (kindIs "slice" (index $o $k)) (index $o $k) -}}{{- $_ := set $tight $k (index $o $k) -}}{{- end -}}
{{- end -}}
{{- if $tight -}}{{- $_ := set $fields "__tighten" $tight -}}{{- end -}}
{{- $_ := set $ov (toString $o.name) $fields -}}
{{- else if hasKey $retired (toString $o.name) -}}
{{/* RETIRED name (files/retired-components.yaml): its pin was deleted when its feature was
     retired, but the live CR's wholesale spec.components still carries it. SKIP it — do not
     append it (no dead CompositionDefinition) and do not fail (that would abort the whole
     umbrella render on every existing install, installer#144 Landmine 1). Deliberately NOT
     an `else` fallthrough: a retired name must be an explicit allowlist entry, never silence
     for any unpinned name. */}}
{{- else -}}
{{/* Unknown name = a CMP-appended catalog blueprint. Guard the footgun: a typo'd known-component
     name (e.g. `snowplowe`) would otherwise silently register a dead CompositionDefinition whose
     chart URL resolves to nothing. Only allow the append when the entry explicitly opts in as a
     registerOnly catalog blueprint — anything else is a mistake, so fail loudly at render time.
     (Retired names are handled by the branch above; a name that is neither pinned nor retired
     still fails here, preserving the typo-guard.) */}}
{{- if not $o.registerOnly -}}{{- fail (printf "components[%s]: unknown name not in files/component-pins.yaml — only registerOnly catalog blueprints may be appended via .Values.components (typo?)" (toString $o.name)) -}}{{- end -}}
{{/* An APPEND registers a brand-new CD, so it needs kind + version (the schema now requires only
     `name`, to let overrides of PINNED components omit them — installer#38). Guard here so an
     append missing them fails loudly instead of registering a broken CompositionDefinition. */}}
{{- if or (not (hasKey $o "kind")) (not (hasKey $o "version")) -}}{{- fail (printf "components[%s]: an appended catalog blueprint needs `kind` and `version` (only overrides of PINNED components may omit them)" (toString $o.name)) -}}{{- end -}}
{{- $extra = append $extra $o -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- range $c := $components -}}
{{- if hasKey $ov (toString $c.name) -}}
{{- range $k, $v := (index $ov (toString $c.name)) -}}
{{- if eq $k "__tighten" -}}
{{- range $tk, $tv := $v -}}
{{- $_ := set $c $tk (concat (index $c $tk | default list) $tv | uniq | sortAlpha) -}}
{{- end -}}
{{- else -}}
{{- $_ := set $c $k $v -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{ dict "components" (concat $components $extra) | toYaml }}
{{- end -}}

{{/* ---------------------------------------------------------------------------------------
     inst.jwtSigningKeyPEM — resolve the authn RS256 JWT signing key.

     TAKES THE LOOKED-UP SECRET AS A PARAMETER AND DOES NOT CALL `lookup` ITSELF. That is the
     whole point of it existing: `helm template` DISABLES lookup, so while the reuse/generate
     decision sat inline in secret.yaml next to its own `lookup` call, only ONE of its two arms
     could ever be rendered — the generate arm, because lookup always came back empty. The arm
     that matters could not be exercised without a cluster, and the arm that runs on a cluster
     was the untested one.

     WHY THE UNTESTED ARM IS THE DANGEROUS ONE. This key signs every JWT authn issues. If the
     reuse arm ever fails to fire — a lookup that returns empty on a cluster where the Secret
     exists, a renamed data key, a nil-map guard that stops matching — the else-arm generates a
     NEW key, helm applies it, authn restarts with it, and EVERY OUTSTANDING TOKEN BECOMES
     INVALID. There is no error anywhere: the render succeeds, the Secret applies cleanly, and
     the only symptom is that every signed-in user is logged out at once and no log says why.
     Rotation is indistinguishable from correct operation in every signal the chart produces.

     So the decision is split out here where .github/scripts/check-signing-key.py can hand it
     both a found Secret and nothing at all, assert the two differ, and assert the found case
     returns THAT key rather than a fresh one. secret.yaml keeps the `lookup` and passes its
     result in; the gate asserts that wiring textually, since it cannot execute it.
     --------------------------------------------------------------------------------------- */}}
{{- define "inst.jwtSigningKeyPEM" -}}
{{- $found := index . 0 -}}
{{- if and $found $found.data (hasKey $found.data "private.pem") -}}
{{- index $found.data "private.pem" | b64dec -}}
{{- else -}}
{{- genPrivateKey "rsa" -}}
{{- end -}}
{{- end -}}

{{/* ---------------------------------------------------------------------------------------
     inst.authnSigningKeySecretName / inst.authnSigningKeyKid — the NAME and the KID of authn's
     JWT signing key, both derived from ONE integer: authn.jwt.keyGeneration.

     WHY A GENERATION COUNTER AND NOT A NAME. authn has no per-token revocation, so the only
     lever against a leaked token is to stop serving the key that signed it. That means a NEW
     key, which means a new Secret, which means a new kid — because a validator caches JWKS by
     kid, and reusing the kid for different key material is the one combination that fails
     silently in both directions (a stale cache accepts tokens signed by the dead key; a fresh
     cache rejects tokens the dead key signed, with no way to tell which happened).

     Deriving BOTH from one counter is the point. Three facts have to agree — the Secret the
     umbrella creates, the Secret name authn mounts, and the kid authn advertises. Exposed as
     three values they can disagree, and every disagreement is quiet: mount the wrong Secret and
     authn signs with a key whose public half is not in its own JWKS, so every token it issues
     is rejected by every verifier, while authn itself logs a clean boot.

     GENERATION 1 IS THE IDENTITY CASE, deliberately. It returns authn's own chart defaults
     (`authn-jwt-signing-key`, `krateo-authn-key-1`, read from authn 0.40.0 values.yaml), so
     every existing cluster renders byte-identical objects and no upgrade rotates anything. A
     rotation is only ever an explicit bump of the counter.

     NEITHER CALLS `lookup`, for the same reason inst.jwtSigningKeyPEM does not: `helm template`
     disables lookup, so anything downstream of it is unreachable in CI. These are pure
     functions of the counter and .github/scripts/check-signing-key.py renders them directly.
     --------------------------------------------------------------------------------------- */}}
{{- define "inst.authnSigningKeySecretName" -}}
{{- $gen := index . 0 | default 1 | int -}}
{{- if le $gen 1 -}}authn-jwt-signing-key{{- else -}}authn-jwt-signing-key-{{ $gen }}{{- end -}}
{{- end -}}

{{- define "inst.authnSigningKeyKid" -}}
{{- $gen := index . 0 | default 1 | int -}}
{{- if le $gen 1 -}}krateo-authn-key-1{{- else -}}krateo-authn-key-{{ $gen }}{{- end -}}
{{- end -}}

{{/* ---------------------------------------------------------------------------------------
     inst.authnPreviousKeys — the OVERLAP list for authn's JWKS, derived from ONE integer
     (authn.jwt.overlapGenerations) on top of the generation counter. Returns a JSON array the
     caller parses with fromJsonArray; a define cannot return a list.

     WHY DERIVED AND NOT SET. keyGeneration is a REVOCATION lever: authn has no per-token
     revocation, so its only purpose is to stop honouring already-issued tokens, and
     compositions.yaml FORCES signKeySecretName and kid for exactly that reason. previousKeys is
     the OPPOSITE lever -- a listed key keeps verifying. Exposed as a plain mirror field the two
     combine into a rotation that invalidates nothing while every signal reports success: new
     Secret created, authn Ready, clean boot. That is the failure check-signing-key.py exists
     for, so the pair must be unexpressible rather than merely refused. An operator writes one
     integer; this derives the list.

     A PREVIOUS KEY NEVER SIGNS. authn's jwks.ParsePreviousKeys reads each file through
     publicKeyFromPEM and keeps ONLY the public half (verified by authn against
     TestParsePreviousKeys, which covers a private PEM and a PKIX PUBLIC KEY). secretKey is
     FORCED to private.pem rather than omitted: authn's chart defaults it to private.pem today,
     but a derived field that silently tracks another chart's default is the coupling the two
     forced fields above already avoid. Retaining the retired PRIVATE key for the overlap is
     therefore a security COST, not a necessity -- a verify-only Secret holding just the public
     half would do. Helm cannot derive a public half from a private PEM (sprig has no such
     function), so that needs a hook Job or the controller and is deliberately NOT in this
     change.

     WHY EXISTENCE IS AN INPUT. authn refuses to START on a previousKeys entry whose Secret or
     key is absent -- the pod hangs mounting the volume, or the parse is a fatal boot error. A
     keyGeneration JUMP (1 -> 3) never creates generation 2's Secret, so a naive
     keyGen-1..keyGen-N range points at a Secret that was never written. Omitting a generation
     that does not exist loses nothing: no token was ever signed with a key that was never
     created. So the caller passes the names it found and this filters to those.

     NEITHER THIS NOR ITS SIBLINGS CALL `lookup`, for the reason spelled out above
     inst.authnSigningKeySecretName: `helm template` disables lookup, so anything downstream of
     it is unreachable in CI. This is a pure function of (generation, overlap, names-that-exist)
     and .github/scripts/check-authn-previous-keys.py renders it directly.
     --------------------------------------------------------------------------------------- */}}
{{- define "inst.authnPreviousKeys" -}}
{{- $gen := index . 0 | default 1 | int -}}
{{- $overlap := index . 1 | default 0 | int -}}
{{- $existing := index . 2 | default (list) -}}
{{- $out := list -}}
{{- $curKid := include "inst.authnSigningKeyKid" (list $gen) -}}
{{- if gt $overlap 0 -}}
{{- range $i := until $overlap -}}
{{- $g := sub $gen (add1 $i) | int -}}
{{- if ge $g 1 -}}
{{- $nm := include "inst.authnSigningKeySecretName" (list $g) -}}
{{- $kid := include "inst.authnSigningKeyKid" (list $g) -}}
{{- /* three refusals authn enforces fatally at startup: a previous kid equal to the current
       one, a duplicate kid, and a Secret that does not exist. */ -}}
{{- if and (ne $kid $curKid) (has $nm $existing) -}}
{{- $dup := "" -}}
{{- range $o := $out -}}{{- if eq (get $o "kid") $kid -}}{{- $dup = "y" -}}{{- end -}}{{- end -}}
{{- if not $dup -}}
{{- $out = append $out (dict "kid" $kid "secretName" $nm "secretKey" "private.pem") -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- $out | toJson -}}
{{- end -}}

{{/* ---------------------------------------------------------------------------------------
     inst.unmetApiGroups — the API groups a component DECLARES and the cluster does not serve.
     Returns a comma-joined list, or "" when every declared group is present.

     inst.crdExists answers "is this component's own CRD served"; inst.requiresApiGroups answers
     "true"/"" for the gate. Neither can say WHICH group is missing, and the gate's whole failure
     mode is that it emits nothing and explains nothing. This names them.
     --------------------------------------------------------------------------------------- */}}
{{- define "inst.unmetApiGroups" -}}
{{- $want := index . 0 -}}{{- $allCRDs := index . 1 -}}
{{- $missing := list -}}
{{- range $g := ($want | default list) -}}
{{- $found := "" -}}
{{- range $allCRDs -}}{{- if eq .spec.group $g -}}{{- $found = "true" -}}{{- end -}}{{- end -}}
{{- if not $found -}}{{- $missing = append $missing $g -}}{{- end -}}
{{- end -}}
{{- $missing | sortAlpha | join "," -}}
{{- end -}}

{{/* ---------------------------------------------------------------------------------------
     inst.unmetKinds -- the CRDs a component DECLARES in `requiresKinds` that the cluster does not
     serve (absent, or present with no served version). Comma-joined and sorted, "" when all are
     served. The per-kind counterpart of inst.unmetApiGroups; inst.requiresKinds is its boolean.
     --------------------------------------------------------------------------------------- */}}
{{- define "inst.unmetKinds" -}}
{{- $want := index . 0 -}}{{- $allCRDs := index . 1 -}}
{{- $missing := list -}}
{{- range $n := ($want | default list) -}}
{{- $found := "" -}}
{{- range $crd := $allCRDs -}}
{{- if eq $crd.metadata.name $n -}}{{- range $crd.spec.versions -}}{{- if .served -}}{{- $found = "true" -}}{{- end -}}{{- end -}}{{- end -}}
{{- end -}}
{{- if not $found -}}{{- $missing = append $missing $n -}}{{- end -}}
{{- end -}}
{{- $missing | sortAlpha | join "," -}}
{{- end -}}

{{/* ---------------------------------------------------------------------------------------
     inst.withheldReason — why a DECLARED component is not being emitted, in words, on the
     component the operator actually named.

     THE DEFECT THIS EXISTS FOR (#614). krateo-observability declares no unsatisfied API group of
     its own. It is withheld because clickhouse-operator is, and clickhouse-operator's declaration
     is the only place the real condition is recorded — a component the operator had no reason to
     look at. Every CompositionDefinition in the chain reports True/True, the composition CRs are
     simply never created, and there is no error anywhere. An operator who enables the
     observability tier without features.ingress gets an install that looks entirely healthy and
     emits nothing.

     Measured as a REGRESSION, not a standing gap: installer 0.3.477 has no requiresApiGroups at
     all and installed the whole tier on a fresh cluster with no cert-manager; 0.3.478 introduced
     them (#594) and a fresh install stops at 33 of 40 declared CRs. The snowplow bench bracketed
     it from outside on 0.3.468 (40/40) and 0.3.506 (33/40).

     Reasons are ordered by what the gate checks first, so the reported reason is the one that
     actually blocks. The transitive arm is bounded rather than recursive because helm templates
     cannot recurse; 6 passes covers this chart's deepest chain (operator -> observability ->
     collector-deployment -> collector-daemonset) with room to spare, and a chain deeper than that
     reports the direct cause rather than silently reporting none.
     --------------------------------------------------------------------------------------- */}}
{{- define "inst.withheldReason" -}}
{{- $top := index . 0 -}}{{- $c := index . 1 -}}{{- $components := index . 2 -}}{{- $allCRDs := index . 3 -}}
{{- $own := include "inst.unmetApiGroups" (list $c.requiresApiGroups $allCRDs) -}}
{{- $ownK := include "inst.unmetKinds" (list $c.requiresKinds $allCRDs) -}}
{{- $held := include "inst.heldForValue" (list $top $c $allCRDs) -}}
{{- if $held -}}
{{- $held -}}
{{- else if eq (include "inst.steppedAside" (list $top $c $allCRDs)) "true" -}}
{{- printf "withheld: only features.%s asks for this component, and the cluster already serves API group(s) %s from an installation that is not managed by this release; a second one is not installed, and the existing one is left as it is" ((default dict $c.fallbackFor).features | join ", ") ((default dict $c.fallbackFor).apiGroups | join ", ") -}}
{{- else if or $own $ownK -}}
{{- $parts := list -}}
{{- if $own -}}{{- $parts = append $parts (printf "API group(s) %s" $own) -}}{{- end -}}
{{- if $ownK -}}{{- $parts = append $parts (printf "CRD(s) %s" $ownK) -}}{{- end -}}
{{- printf "withheld: this component requires %s, which the cluster does not serve" (join " and " $parts) -}}
{{- else -}}
{{/* build the set of components whose OWN declared groups are unmet */}}
{{- $unmet := dict -}}
{{- range $x := $components -}}
{{- $m := include "inst.unmetApiGroups" (list $x.requiresApiGroups $allCRDs) -}}
{{- $mk := include "inst.unmetKinds" (list $x.requiresKinds $allCRDs) -}}
{{- if $mk -}}{{- $m = ternary (printf "%s and CRD(s) %s" $m $mk) (printf "CRD(s) %s" $mk) (ne $m "") -}}{{- end -}}
{{- if $m -}}{{- $_ := set $unmet $x.name $m -}}{{- end -}}
{{- end -}}
{{/* bounded transitive walk over deps */}}
{{- $seen := dict -}}
{{- $frontier := ($c.deps | default list) -}}
{{- range $pass := until 6 -}}
{{- $next := list -}}
{{- range $d := $frontier -}}
{{- if not (hasKey $seen $d) -}}
{{- $_ := set $seen $d true -}}
{{- range $x := $components -}}{{- if eq $x.name $d -}}{{- $next = concat $next ($x.deps | default list) -}}{{- end -}}{{- end -}}
{{- end -}}
{{- end -}}
{{- $frontier = $next -}}
{{- end -}}
{{- $blockers := list -}}
{{- range $d, $_v := $seen -}}
{{- if hasKey $unmet $d -}}{{- $blockers = append $blockers (printf "%s needs %s" $d (index $unmet $d)) -}}{{- end -}}
{{- end -}}
{{- if $blockers -}}
{{- printf "withheld: a dependency requires an API group the cluster does not serve -- %s" ($blockers | sortAlpha | join "; ") -}}
{{- else -}}
{{/* Read the SAME resolver inst.emitDecision read, not a separately derived answer to a similar
     question (#477 follow-on). A crdExists-at-the-pin check here names a reason the decision did
     not act on, because the decision now accepts an older served tag. */}}
{{- $etag := include "inst.emitTag" (list $top $c.kind $c.name $c.version $allCRDs $c.namespace) -}}
{{/* Ask existence the way inst.emitDecision asks it -- version-agnostically. A reason derived from
     a different question than the decision acted on is how this reporter came to contradict the
     gate once already. */}}
{{- $any := include "inst.compositionExistsAny" (list $top $c.kind $c.name $allCRDs $c.namespace) -}}
{{- if not $etag -}}
{{- printf "withheld: no CRD serves kind %s at version %s and no live instance exists at any served version to keep alive (normal before first creation; persistent means crdgen rejected the CRD)" $c.kind (toString $c.version) -}}
{{- else if and ($c.deps | default list) (ne $any "true") -}}
{{- printf "withheld: dependencies not Ready yet and no live instance to keep alive -- %s" (($c.deps | default list) | sortAlpha | join ",") -}}
{{- else if ($c.deps | default list) -}}
{{/* A live instance EXISTS and the CRD serves a version, so inst.emitDecision would have emitted
     it on the $exists escape. If this component is nonetheless withheld, the gate and this
     reporter disagree and that must be said, not papered over with the deps message. */}}
{{- printf "withheld: NO REASON FOUND -- a live instance of %s/%s exists at a served version and the $exists escape should have emitted it, so the emission gate and this reporter disagree. That is a bug in one of them; please report it." $c.kind $c.name -}}
{{- else -}}
{{/* No deps, CRD served, no unmet groups -- the gate's own terms are all satisfied, so this
     component should have been emitted. Reaching here means the gate and this reporter disagree,
     which is a defect in one of them and must not print as a reason. An empty dep list rendered
     into "dependencies not Ready yet -- " is the shape that would hide it. */}}
{{- printf "withheld: NO REASON FOUND -- this component has no dependencies, its CRD is served and its declared API groups are present, so the emission gate and this reporter disagree. That is a bug in one of them; please report it." -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/* ---------------------------------------------------------------------------------------
     inst.servedTags — the apiVersion tags a Kind's generated CRD actually SERVES, space-joined.

     inst.crdExists answers "is THIS version served" and cannot say what else is. This can, which
     is what makes it possible to keep a live composition alive at a version the cluster still
     answers on while a bump is in flight.
     --------------------------------------------------------------------------------------- */}}
{{/* --------------------------------------------------------------------------------------
     inst.jsonSchemaConfigmaps — the jsonschema ConfigMap names a blueprint's readers must be able to
     `get`, as a space-separated list. args: (list "Kind" "chartVersion" $allCRDs)

     WHY THE GRANT EXISTS. A tenant's blueprint create form is EMPTY without it. The form's schema
     source is core-provider's `<resource>-<version>-jsonschema-configmap`, and tenants cannot read
     the CRD fallback by design -- so Bob saw "This blueprint is still being registered". Diego chose
     to have core-provider write that ConfigMap next to its CompositionDefinition; this is the read
     grant that lets the group see it once it is there.

     THE NAME FORMAT IS CONFIRMED TWO WAYS by acmp, which is why it is safe to construct:
       code (core-provider 2.13.103): getJsonSchemaConfigmapNN = nn.Name + "-jsonschema-configmap",
         where nn.Name = fmt.Sprintf("%s-%s", gvr.Resource, gvr.Version) -- no truncation, no
         transform, and gvr.Version is the CRD version string (v0-2-61), not the chart's 0.2.61;
       live demo: 55 *-jsonschema-configmap objects, of which 54 of 54 composition ones match
         <plural>-<a SERVED crd version>-jsonschema-configmap exactly. The 55th is
         installer-core-provider-jsonschema-configmap, not a composition CRD, so out of scope.

     THE NAME IS A CONTRACT, AND IT IS NOW TEST-PROTECTED UPSTREAM (asked and answered
     2026-11-24). core-provider#651 makes the ConfigMaps MOUNTED ON THE CORE-PROVIDER POD
     immutable and named by content digest -- `<fullname>-cdc-deployment-<digest>` and so on --
     so an old pod keeps its own templates instead of the kubelet refreshing a new chart's
     templates underneath it (acmp's globex incident rolled 7 broken controllers that way).
     THAT CHANGE DOES NOT TOUCH THESE OBJECTS. The per-composition
     `<plural>-<version>-jsonschema-configmap` names are rendered by core-provider from
     assets/jsonSchemaConfigmap.yaml, whose `name:` is unchanged, and the portal depends on the
     same name (Diego, 2026-11-16). core-provider has asked their build to keep a test on it.
     Four ConfigMaps are mounted on 057, not five: the fifth,
     `<fullname>-service-configmap`, appears only with cdc.metrics.enabled, which 057 does not
     set.
     WHY THIS IS WORTH A PARAGRAPH RATHER THAN A LINE: the derivation below would have broken
     SILENTLY. A name that does not resolve reads as "no such ConfigMap", not as an error, so a
     digest-renaming of these objects would have produced an absence rather than a failure. The
     answer is recorded here because the next person to read this lookup will ask the same
     question, and the announcement that prompted it did not distinguish the 4 mounted objects
     from the 55 per-composition ones.

     THE PLURAL COMES FROM THE CRD, NOT FROM A RULE. `SelfserviceKrateo` pluralises to
     `selfservicekrateoes`, which crdgen decides and no pluralisation rule I could write would
     reproduce. So it is read from the CRD whose group is composition.krateo.io and whose names.kind
     matches -- the same match inst.servedTags makes.

     EVERY SERVED VERSION *PLUS* THE PINNED ONE, deduped, and that removes a window acmp had already
     accepted. During a version bump the portal reads .compdef.status.apiVersion, so a grant naming
     only the pinned version leaves the form empty until the CD migrates; one naming only the served
     version goes stale forever. Naming both means the OUTGOING ConfigMap stays readable until its CRD
     version stops being served, and the INCOMING one is readable the moment it exists. The list is
     rebuilt every render, so a version that stops being served drops out by itself.

     EMPTY WHEN LOOKUP IS EMPTY, deliberately. Under `helm template` lookup is disabled, $allCRDs is
     empty, and the plural is unknowable -- so this returns nothing and the caller omits the rule.
     An absent rule is a visible empty form; a GUESSED resourceNames entry is a grant that silently
     matches nothing, which looks configured and is not.
     -------------------------------------------------------------------------------------- */}}
{{- define "inst.jsonSchemaConfigmaps" -}}
{{- $kind := index . 0 -}}{{- $ver := index . 1 -}}{{- $allCRDs := index . 2 -}}
{{- $plural := "" -}}
{{- $served := list -}}
{{- range $allCRDs -}}
{{- if and (eq .spec.group "composition.krateo.io") (eq .spec.names.kind $kind) -}}
{{- $plural = .spec.names.plural -}}
{{- range .spec.versions -}}{{- if .served -}}{{- $served = append $served .name -}}{{- end -}}{{- end -}}
{{- end -}}
{{- end -}}
{{- $out := list -}}
{{- if $plural -}}
{{- $want := printf "v%s" ($ver | toString | replace "." "-") -}}
{{- range $t := (append $served $want | uniq) -}}
{{- if $t -}}{{- $out = append $out (printf "%s-%s-jsonschema-configmap" $plural $t) -}}{{- end -}}
{{- end -}}
{{- end -}}
{{- $out | uniq | sortAlpha | join " " -}}
{{- end -}}


{{- define "inst.servedTags" -}}
{{- $kind := index . 0 -}}{{- $allCRDs := index . 1 -}}
{{- $tags := list -}}
{{- range $allCRDs -}}
{{- if and (eq .spec.group "composition.krateo.io") (eq .spec.names.kind $kind) -}}
{{- range .spec.versions -}}{{- if .served -}}{{- $tags = append $tags .name -}}{{- end -}}{{- end -}}
{{- end -}}
{{- end -}}
{{- $tags | join " " -}}
{{- end -}}

{{/* ---------------------------------------------------------------------------------------
     inst.emitTag — THE single resolution of "which apiVersion is this component emitted at".

     Returns an apiVersion tag (e.g. `v1-8-90`), or "" when nothing should be emitted. The gate,
     the existence check and the emitted `apiVersion:` all call this, because deriving that fact at
     more than one call site is exactly how they come to disagree -- the defect this fixes.

     THE DEFECT (installer#477). The gate used to AND `inst.crdExists $c.version` OUTSIDE the
     `$exists` escape. At the instant a component's pin bumps, the generated CRD does not yet serve
     the new version -- the bumped CompositionDefinition is what causes crdgen to create it -- so
     the conjunct failed, `$exists` was never consulted, the composition vanished from the manifest
     and helm PRUNED the live CR. The escape added on 2026-07-08 to stop exactly that could not
     help, because it sat inside the conjunct that failed.

     Measured, not theorised: the identical construction in krateo-blueprints' openstack umbrella
     pruned 34 live composition CRs on 2026-11-04, leaving 27 helm releases with nothing driving
     them. Their escape was MORE permissive than ours -- version-agnostic -- and it made no
     difference, because the outer conjunct fails first. And core-provider measured their half:
     ApplyOrUpdateCRD waited on `crd.IsReady`, which checks only `Established` -- already true from
     the PREVIOUS version and never false across an update -- so nothing had ever established that
     the new version was servable. Their #343 bounds that window; it cannot order their return
     against this template's next render.

     THE RESOLUTION, in order:
       1. the target version is served            -> the target. Steady state, and the normal case
                                                     once crdgen has caught up.
       2. the target is NOT served, but the live instance exists at a version that IS
                                                  -> THAT version. The bump instant: keep rendering
                                                     the object that already exists, at a version the
                                                     cluster still serves. Two separate reasons, and
                                                     they are worth keeping apart because they fail
                                                     differently:
                                                       PRESENT rather than absent -- this is what
                                                         stops the prune. Helm prunes what leaves the
                                                         manifest; the defect above is an ABSENCE,
                                                         not a version mismatch.
                                                       at a SERVED version -- this is what stops the
                                                         apply being REJECTED. Emitting an unserved
                                                         apiVersion is a different failure from being
                                                         pruned, and reads nothing like it.
                                                     Deliberately NOT claimed here: that helm would
                                                     treat the same object at a new apiVersion as a
                                                     delete-and-create. openstack-as-a-service
                                                     measured the opposite on k3s (helm does not match
                                                     on version) and core-provider confirmed it in
                                                     plumbing's Reconcile; this session has not
                                                     reproduced either, so the reasoning above is
                                                     written to hold whichever way that falls.
                                                     It migrates on a later pass, once (1) becomes
                                                     true.
       3. neither                                 -> "". First creation before the CRD is servable,
                                                     or a CRD crdgen rejected. Withholding is
                                                     correct: there is nothing to preserve and no
                                                     version to emit at.

     Case 2 is the whole fix. It is deliberately conditioned on the instance EXISTING: without that
     it would emit a brand-new object at a stale version, which is a different defect.
     --------------------------------------------------------------------------------------- */}}
{{/* inst.emitTagFrom — the DECISION, as a pure function of facts already gathered.

     Split out from inst.emitTag for the same reason inst.jwtSigningKeyPEM was split from
     secret.yaml: the resolution's interesting arm depends on a `lookup`, and `helm template`
     DISABLES lookup -- so while the decision lived beside its own lookup, the only arm a test
     could reach was the one that does not matter. Taking the lookup's RESULT as an argument makes
     every arm reachable with no cluster and no fake-cluster plugin.

     Arguments: the wanted tag, the space-joined served tags, and the tag at which the live
     instance was found ("" if it was not found, or if lookup was unavailable). */}}
{{- define "inst.emitTagFrom" -}}
{{- $want := index . 0 -}}{{- $servedStr := index . 1 -}}{{- $existingTag := index . 2 -}}
{{- $served := splitList " " ($servedStr | toString) -}}
{{- if has $want $served -}}{{- $want -}}
{{- else if and $existingTag (has $existingTag $served) -}}{{- $existingTag -}}
{{- end -}}
{{- end -}}

{{- define "inst.emitTag" -}}
{{- $top := index . 0 -}}{{- $kind := index . 1 -}}{{- $name := index . 2 -}}{{- $ver := index . 3 -}}{{- $allCRDs := index . 4 -}}
{{/* The pin's own namespace, optional as in inst.ready. Without it a component that lives outside namespaces.krateo is looked for in
     the wrong place while its version changes: no tag is found, it is not rendered, and helm deletes it. */}}
{{- $nsArg := "" -}}{{- if gt (len .) 5 -}}{{- $nsArg = index . 5 -}}{{- end -}}
{{- $want := printf "v%s" ($ver | toString | replace "." "-") -}}
{{- $servedStr := include "inst.servedTags" (list $kind $allCRDs) -}}
{{/* Find the tag the live instance is actually served at, if any. Only consulted when the wanted
     tag is not served -- that is the bump instant -- so the common path costs no extra lookup. */}}
{{- $existing := "" -}}
{{- if not (has $want (splitList " " $servedStr)) -}}
{{- range $t := splitList " " $servedStr -}}
{{- if and (not $existing) $t -}}
{{- $ns := include "inst.compositionNamespace" (list $top $name $nsArg) -}}
{{- if (eq (include "inst.namespaceThere" (list $top $ns)) "true") -}}{{- if lookup (printf "composition.krateo.io/%s" $t) $kind $ns $name -}}
{{- $existing = $t -}}
{{- end -}}{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- include "inst.emitTagFrom" (list $want $servedStr $existing) -}}
{{- end -}}

{{/* inst.compositionExistsAny — does the live instance exist at ANY SERVED tag?
     args: (list $ "Kind" "name" $allCRDs)

     This is the right shape for every EXISTENCE question, and the wrong one for the emitted
     apiVersion. The two must not share a helper, which is the mistake this replaces.

     inst.emitTag PREFERS THE TARGET, correctly: once crdgen serves the new version that is what a
     composition should be emitted at, so the cdc performs the origin-version migration. But asking
     "does this still exist?" at the tag we would EMIT it at is a DIFFERENT question, and it is
     wrong in a cell the first #477 fix did not cover: when the CRD serves the old AND the new
     version and the instance has not migrated yet, inst.emitTag returns the new tag, a lookup
     there MISSES the instance living at the old one, and the caller concludes it is gone. For
     inst.dependentsGone that deletes a draining component WITH A DEPENDENT STILL PRESENT; for
     inst.compositionExists it deregisters a CompositionDefinition under a live CR; for the gate's
     own escape it prunes the instance it exists to protect.

     krateo-blueprints' openstack umbrella uses a version-agnostic escape and said so; this is why.
     An existence check must be permissive, because its job is to STOP a deletion. */}}
{{/* inst.declaredSpecKeys — the top-level `spec` property names a (Kind, served tag) can HOLD.
     args: (list "Kind" "v0-2-6" $allCRDs)
     returns: "*" when it cannot be determined or the schema is OPEN, else the space-joined key names.

     WHY A SENTINEL RATHER THAN AN EMPTY STRING. "" is ambiguous: it is also what a CRD declaring zero
     spec properties would yield, and a caller reading "" as "allow everything" would then write into
     a schema that holds nothing. "*" says "no opinion" and nothing else can produce it.

     WHY THIS EXISTS. The chart writes installer-computed wiring onto component CRs. Where the CRD
     version it is written AT does not declare the key, the apiserver PRUNES it and the write reports
     success. Measured on 057 against the umbrella's own helm manifest (installer#936):

         key              written  declared  PRUNED
         hitlApproval          8         5       3   ClickstackAgent, IncidentAgent, NightlyReview
         rollGuard             9         8       1   NightlyReview
         vertexAI             10         9       1   NightlyReview
         agentgateway         11        10       1   NightlyReview

     All three owners confirmed the keys are genuinely INERT for their agents and declined to declare
     them just to turn a gate green -- which was the right instinct, and is why the fix belongs here.

     FAIL-SAFE DIRECTION IS DELIBERATE. When the CRD or the version is absent, or the schema is open,
     this returns "*" and callers write the key as they do today. The current behaviour is "write and
     let the apiserver prune", so falling back to it is never worse than today -- whereas failing
     closed would silently stop writing values that DO land, which is a regression nobody would see.
     A lookup returning nothing is the normal state under `helm template`, so this matters. */}}
{{- define "inst.declaredSpecKeys" -}}
{{- $kind := index . 0 -}}{{- $tag := index . 1 -}}{{- $allCRDs := index . 2 -}}
{{- $out := "*" -}}
{{- range $crd := (default list $allCRDs) -}}
{{- if and (eq (dig "spec" "group" "" $crd) "composition.krateo.io") (eq (dig "spec" "names" "kind" "" $crd) $kind) -}}
{{- range $v := (default list (dig "spec" "versions" list $crd)) -}}
{{- if and $v.served (eq ($v.name | toString) ($tag | toString)) -}}
{{- $sp := dig "schema" "openAPIV3Schema" "properties" "spec" dict $v -}}
{{- $props := dig "properties" dict $sp -}}
{{- $preserve := dig "x-kubernetes-preserve-unknown-fields" false $sp -}}
{{- $addl := dig "additionalProperties" false $sp -}}
{{/* additionalProperties: false is CLOSED. additionalProperties: {a schema} is open. */}}
{{- $openAddl := kindIs "map" $addl -}}
{{- if or $preserve $openAddl -}}
{{- $out = "*" -}}
{{- else if $props -}}
{{- $out = (keys $props | sortAlpha | join " ") -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- $out -}}
{{- end -}}


{{/* inst.canHold — may this (Kind, tag) hold `spec.<key>`?  "true" or "".
     args: (list "Kind" "v0-2-6" $allCRDs "hitlApproval")

     "*" from inst.declaredSpecKeys means no opinion, so this returns "true" -- see the fail-safe
     note there. The point of routing every write site through ONE predicate is that the steady-state
     prune (#936) and the BUMP-INSTANT prune are the same question asked at different moments: acmp
     pinned keycloak 0.4.1 and set a new node's value in the same roll, inst.emitTagFrom emitted the
     CR at the OLD served version whose schema lacked the node, and the value was pruned while the
     write reported success. One predicate, both moments. */}}
{{- define "inst.canHold" -}}
{{- $kind := index . 0 -}}{{- $tag := index . 1 -}}{{- $allCRDs := index . 2 -}}{{- $key := index . 3 -}}
{{- $declared := include "inst.declaredSpecKeys" (list $kind $tag $allCRDs) -}}
{{- if eq $declared "*" -}}true
{{- else if has $key (splitList " " $declared) -}}true
{{- end -}}
{{- end -}}


{{- define "inst.compositionExistsAny" -}}
{{- $top := index . 0 -}}{{- $kind := index . 1 -}}{{- $name := index . 2 -}}{{- $allCRDs := index . 3 -}}
{{/* THE NAMESPACE IS A PARAMETER, and before 2026-11-18 it was hardcoded to namespaces.krateo.
     That was correct while every composition instance lived there. It stopped being correct in the
     change that let a pinned component target its own namespace (installer#1029):
     compositions.yaml now emits `namespace: {{ $c.namespace | default ... }}`, so a
     namespace-targeted component's instance is NOT in namespaces.krateo and a lookup there finds
     nothing.

     WHICH CONSUMER THIS ACTUALLY BREAKS. I first wrote that the hazard was inst.emitDecision's
     `or $deps $exists` escape hatch never opening, so a deps flap would prune a live workload. THAT
     IS WRONG for the component this matters for: inst.depsReady starts at "true" and ranges over
     the dep list, so a component with NO deps -- which kyverno is -- always has $deps="true" and
     never consults $exists at all. I measured that after writing the claim, not before.

     The reachable consumer is definitions.yaml's third arm:

         {{- if or $c.registerOnly (compEnabled ...) (compositionExists ...) }}

     which keeps a DEFINITION registered while its composition is still live. Read with the wrong
     namespace it is permanently false, so with the FEATURE OFF and a composition still present the
     CompositionDefinition is deregistered and its generated CRDs garbage-collected out from under
     that live composition. The helper's own comment two definitions below calls this "the
     orphaned-CR outcome this helper was added to prevent".

     WHY IT IS REACHABLE AND NOT THEORETICAL. kyverno is gated on features.identityLifecycle, TRUE
     on demo and FALSE on 057, and demo's Kyverno release already exists in namespace `kyverno` --
     adopting it is what tag K does. So turning identityLifecycle off on demo, for any reason, would
     GC the Kyverno CRDs from under a running install, and ClusterPolicy tenant-namespace-on-login
     depends on that install. The keycloak-provider-kog session is holding off exactly that step in
     its Arm A rehearsal until this is fixed.

     inst.dependentsGone and the withheld reporter take the same parameter for the same reason: a
     reason derived from a different question than the decision acted on is how that reporter came
     to contradict the gate once already.

     THIS CHANGE HAS NO UNIT TEST, AND THAT IS A HARNESS LIMIT RATHER THAN A CHOICE. I tried to
     build one and measured why it cannot exist here: helm-unittest's `lookup` fake does not serve
     this composition lookup at all. definitions.yaml renders 41 documents with the feature off and
     41 with the feature off PLUS a Kyverno composition fixture -- the third arm never fires. I then
     forced the lookup back to namespaces.krateo with the fixture ALSO in namespaces.krateo, so both
     sides agreed on the release namespace, and it was still 41. So the failure is the fake, not the
     namespace, and no arrangement of fixtures can exercise this path. (The same harness DOES serve
     other namespaced custom resources -- httproutes_test.yaml documents kind-specific quirks in it,
     including a kind named `Gateway` resolving to an empty dict whatever group it is under.)

     THE CONTROL THAT PROVES THE PATH IS REACHABLE AT ALL: with features.identityLifecycle TRUE the
     kyverno CompositionDefinition renders and `spec.chart.version: 3.9.4` is selectable, and the
     document count goes 41 -> 45. So the template and the selector are right; only the lookup is
     unserved.

     SO THE VERIFICATION IS AN INTEGRATION STEP, named rather than skipped: on a cluster where a
     Kyverno composition is LIVE in namespace `kyverno`, turn features.identityLifecycle OFF and
     assert the CompositionDefinition is still registered and its CRDs still present. That is
     precisely the step keycloak-provider-kog is holding in its Arm A rehearsal, and it is the only
     place this can be measured. Do not record this as verified until that step reports. */}}
{{- $ns := include "inst.compositionNamespace" (list $top $name (index . 4)) -}}
{{- $found := "" -}}
{{- range $t := splitList " " (include "inst.servedTags" (list $kind $allCRDs)) -}}
{{- if and (not $found) $t -}}
{{- if (eq (include "inst.namespaceThere" (list $top $ns)) "true") -}}{{- if lookup (printf "composition.krateo.io/%s" $t) $kind $ns $name -}}{{- $found = "true" -}}{{- end -}}{{- end -}}
{{- end -}}
{{- end -}}
{{- $found -}}
{{- end -}}


{{/* ---------------------------------------------------------------------------------------
     inst.componentValuesPatch — componentValues for the CR merge patch, with explicit nulls
     for every path named in .Values.componentValuesUnset.

     WHY THIS EXISTS. components-patch.json is applied as an RFC-7386 merge patch, where an
     OMITTED key is PRESERVED and only an explicit null deletes. That is deliberate — it is what
     stops a chart upgrade clobbering operator-set values (see self-bootstrap.yaml) — but it also
     means a componentValues key could be SET and CHANGED and never REMOVED. Deleting it from the
     values file was silently inert: helm reported the new values while the CR kept the old ones.

     Measured on krateo-057, 2026-11-07: after removing componentValues.authn.env entirely and
     rolling 0.3.519, the live CR still held {"env":{"AUTHN_DEBUG":"false","AUTHN_DUMP_ENV":"false"}}
     and the rendered ConfigMap still carried AUTHN_DUMP_ENV. A sweep then found NINE components
     whose live componentValues were explained by neither the values file nor a schema default —
     so the CR was no longer reconstructible from the repo.

     An explicit null in the VALUES cannot express this: the schema types these fields (string,
     object), so helm refuses a null before the patch is ever built. Hence a separate, additive
     key whose only job is removal — it loosens no existing type, and it makes a removal a
     DECLARED act that a gate can check rather than an impossible one.

     Paths are dotted and relative to componentValues:
         componentValuesUnset:
           - authn.env.AUTHN_DUMP_ENV      removes that one key
           - authn.env                     removes the whole object
     A path whose parent is absent is a no-op, not an error: re-running an unset after it has
     taken effect must stay safe, or the values file becomes un-rerunnable.
*/}}
{{/*
inst.componentValuesResolved — .Values.componentValues plus DERIVED defaults that cannot live in
values.yaml because they depend on other values.

WHY THIS EXISTS. A blueprint chart whose values.schema.json marks a key `required` makes that key
MANDATORY on the generated Composition CR, and the umbrella emits that CR carrying only what
componentValues supplies — the component chart's own values.yaml defaults do NOT populate it. So a
missing required key makes the CR uncreatable, and because the rejection happens inside the
Installer composition's own helm reconcile it freezes EVERY component. Measured twice on
krateo-demo 2026-11-11: keycloak 0.2.3 (`spec.db`/`spec.keycloak`) froze all 108 managed children.

A plain default in values.yaml covers the keys that are constant. This helper covers the ones that
are NOT: keycloak-config-kog's `keycloak.baseUrl` is an in-cluster Service URL whose NAMESPACE is
whatever `namespaces.krateo` is set to. Hardcoding the upstream chart's own default would be wrong
for us twice over — it names `keycloak-system`, while Krateo installs every composition into
`namespaces.krateo` (krateo-system on both 057 and demo), and it would silently stop being true the
moment someone changed that value.

An explicitly set componentValues value always wins; this only fills an ABSENT key.

Returns the resolved map. Used by the fresh-install CR AND, through inst.componentValuesPatch, by
the surgical upgrade patch — so the two paths cannot drift.
*/}}
{{/* --------------------------------------------------------------------------------------
     inst.kogUrls — keycloak-config-kog's three DERIVED values, as a map.
     args: (list $top)   ->  JSON {baseUrl, tokenEndpoint, bootstrapNamespace,
                                   deriveAllowedNamespaces, allowedNamespaces}

     OUTPUTS
       baseUrl, tokenEndpoint, bootstrapNamespace   derived from namespaces.krateo and
                                                    keycloak.keycloak.http.relativePath.
       deriveAllowedNamespaces                      bool: true when identity-lifecycle's
                                                    accessRequest.enabled OR agentClientRequests.enabled
                                                    is true.
       allowedNamespaces                            the list forcePath writes to
                                                    admission.allowedNamespaces: the operator's own
                                                    list plus identity-lifecycle.accessRequest.namespace,
                                                    as `concat | uniq | sortAlpha`. THE DEDUP IS HERE
                                                    BECAUSE THE CRD CANNOT ENFORCE UNIQUENESS: crdgen
                                                    emits nothing for uniqueItems (0 occurrences across
                                                    the served Installer CRD), so the template is the
                                                    only place it can happen.
     REFUSES THE RENDER when either flag is true and accessRequest.namespace is absent or empty (see the
     comment at the check below). Gated on the flags: both false or absent never fails.

     EXTRACTED SO IT CAN BE TESTED, exactly as inst.platformRoutes was. The derivation lived inline
     in compositions.yaml, and that file emits a component only when all its `deps` are Ready
     (Pass B, inst.depsReady) -- keycloak-config-kog has SIX. So asserting it through a render needs a
     fixture carrying six Ready dep compositions, which is a lot of scaffolding to get at three
     printf calls. A helper can be probed directly with synthetic values.

     WHY THESE ARE DERIVED AND NOT FILLED. They used to be filled into the CR by
     inst.componentValuesResolved "only if absent". That helper feeds BOTH the fresh-install CR and
     inst.componentValuesPatch -- the merge patch applied on EVERY upgrade -- so the value was written
     into the CR, became explicit, and the guard never fired again. keycloak-provider-kog measured the
     consequence on krateo-057: both URLs frozen WITHOUT /keycloak since first install, so #968's
     relativePath derivation was correct and unreachable.

     relativePath is trimSuffix'd. values.schema.json's pattern already refuses `/keycloak/` and `/`
     at chart load, so this is unreachable from a NEW value -- it exists for a value that was written
     before the pattern did, which is the case a schema cannot repair. Keeping it is cheap; relying on
     the pattern alone would not cover the clusters that already carry one.
     -------------------------------------------------------------------------------------- */}}
{{- define "inst.kogUrls" -}}
{{- $top := index . 0 -}}
{{- $ns := $top.Values.namespaces.krateo -}}
{{- $rel := trimSuffix "/" (dig "keycloak" "keycloak" "http" "relativePath" "" (default dict $top.Values.componentValues)) -}}
{{- $cvs := (default dict $top.Values.componentValues) -}}
{{- $idl := (index $cvs "identity-lifecycle" | default dict) -}}
{{- /* admission.allowedNamespaces: every namespace identity-lifecycle creates keycloak.ogen.krateo.io
       objects in, DERIVED from componentValues.identity-lifecycle.accessRequest.namespace.
       identity-lifecycle creates them there through three paths: (a) APPROVING an access request creates
       a GroupMembership in the request's namespace, whose controller creates a KeycloakUserGroupMembership
       in that same namespace; (b) group ADOPTION creates adopted-* GroupMemberships in
       accessRequest.namespace, with the same consequence; (c) agentClientRequests (which itself requires
       accessRequest) creates a KeycloakClientEnablement there. So the namespace is derived when
       accessRequest.enabled OR agentClientRequests.enabled is true. (Memberships of realm users[].groups
       live in the release namespace, which the chart already allows, so nothing is derived for them.)
       Both flags false/absent -> nothing derived; a flag true with the source absent or empty -> the
       render FAILS (no fallback value). The identity-lifecycle COMPONENT is deliberately not tested for
       enablement: this helper sees only the values, and the componentValues leaves are the operator's
       declaration that the feature is on; an extra allowed namespace is harmless, a missing one is a
       denial at use time. The operator's own list is kept and the result is deduplicated here, because
       the CRD cannot enforce uniqueness (crdgen emits nothing for uniqueItems). The chart separately
       adds the release namespace. */ -}}
{{- $arNs := dig "accessRequest" "namespace" "" $idl -}}
{{- $own := dig "admission" "allowedNamespaces" (list) (index $cvs "keycloak-config-kog" | default dict) -}}
{{- $allowed := dict "derive" false "list" $own -}}
{{- $arOn := eq (toString (dig "accessRequest" "enabled" false $idl)) "true" -}}
{{- $acrOn := eq (toString (dig "agentClientRequests" "enabled" false $idl)) "true" -}}
{{- if or $arOn $acrOn -}}
{{- /* REFUSE rather than skip. With a feature on and the namespace unset, identity-lifecycle still
       creates its objects in ITS OWN chart-default namespace, which would then be missing from
       admission.allowedNamespaces and DENIED by the admission policy at use time: a feature the operator
       just switched on would fail later, elsewhere, for a reason pointing at neither. No default is
       written here: a copied namespace would be a value with no source. */ -}}
{{- if or (not (kindIs "string" $arNs)) (eq $arNs "") -}}
{{- fail (printf "installer: componentValues.identity-lifecycle.%s.enabled is true, so keycloak-config-kog's admission.allowedNamespaces is derived from componentValues.identity-lifecycle.accessRequest.namespace, and that leaf is unset or empty. Set it explicitly: identity-lifecycle creates keycloak.ogen.krateo.io objects (GroupMemberships and their KeycloakUserGroupMemberships, KeycloakClientEnablements) in that namespace, and leaving it unset would let it create them in a namespace the admission policy denies. There is deliberately no default." (ternary "accessRequest" "agentClientRequests" $arOn)) -}}
{{- end -}}
{{- $_ := set $allowed "derive" true -}}
{{- $_ := set $allowed "list" (concat $own (list $arNs) | uniq | sortAlpha) -}}
{{- end -}}
{{- dict
     "deriveAllowedNamespaces" $allowed.derive
     "allowedNamespaces" $allowed.list
     "baseUrl" (printf "http://keycloak-service.%s.svc.cluster.local:8080%s" $ns $rel)
     "tokenEndpoint" (printf "http://keycloak-service.%s.svc.cluster.local:8080%s/realms/master/protocol/openid-connect/token" $ns $rel)
     "bootstrapNamespace" $ns
   | toJson -}}
{{- end -}}

{{/* inst.realmStepUpPortalFlowAlias -- the alias of the browser flow that krateo-keycloak-realm binds to the portal client, which
     selfservice-krateo must also bind every child's sign-in client to (ConfigMap selfservice-platform, key
     parent-sso-step-up-flow-alias). Returns the alias, or "" when nothing is known for certain.

     The realm chart's own rule (its helper for the effective alias of the portal's step-up flow, read in charts 0.25.0 and 0.30.0):
       stepUpLadder.enabled false       no ladder, no flow           -> ""
       enabled, realmFlow false         <stepUpLadder.flowAlias>
       enabled, realmFlow true          <stepUpLadder.flowAlias>-levels   (a NEW flow; the existing one stays, unbound)
     stepUpLadder.flowAlias is read from componentValues.krateo-keycloak-realm, the value the realm composition itself gets. When it is
     unset the realm chart's own default applies, krateo-portal-stepup, which is written HERE as the one literal fallback (it is the
     only copy in this chart; a test pins the relation to the composition's value for every case that sets one). "" when the realm is not
     a component of this installation (absent, registerOnly or switched off), or the ladder is not on: the caller then writes nothing. */}}
{{- define "inst.realmStepUpPortalFlowAlias" -}}
{{- $top := . -}}
{{- $on := false -}}
{{- range $m := (include "inst.componentsYaml" $top | fromYaml).components -}}
{{- if and (eq (toString $m.name) "krateo-keycloak-realm") (not $m.registerOnly) (eq (include "inst.compEnabled" (list $top $m)) "true") -}}{{- $on = true -}}{{- end -}}
{{- end -}}
{{- $cv := default dict $top.Values.componentValues -}}
{{- $lad := (include "inst.digSafe" (dict "from" $cv "path" (list "krateo-keycloak-realm" "stepUpLadder") "default" dict) | fromJson).v -}}
{{- if and $on (kindIs "map" $lad) (eq (toString (get $lad "enabled")) "true") -}}
{{- $fa := get $lad "flowAlias" -}}
{{- if not (and (kindIs "string" $fa) (ne $fa "")) -}}{{- $fa = "krateo-portal-stepup" -}}{{- end -}}
{{- if eq (toString (get $lad "realmFlow")) "true" -}}{{- printf "%s-levels" $fa -}}{{- else -}}{{- $fa -}}{{- end -}}
{{- end -}}
{{- end -}}

{{/* inst.idlAccessRequestKeycloak -- what the installer KNOWS FOR CERTAIN about identity-lifecycle's accessRequest.keycloak
     url, realm and issuer. args: (list $top $components). Returns JSON {derive: bool, url, realm, issuer}.

     derive is true only when ALL hold: access requests are effectively on (inst.featureEnabled "accessRequests": the feature
     or the leaf), the installer itself renders Keycloak (the `keycloak` pin is not registerOnly and inst.compEnabled) and the
     platform realm (the krateo-keycloak-realm pin, same test), and componentValues.keycloak.keycloak.hostname is a string that
     starts with http:// or https:// (the keycloak chart's own schema requires https://<host>[/path], no trailing slash, and
     builds the token issuer from it; a value without a scheme would give a wrong issuer, which nothing refuses, so nothing is
     derived from it). With an external Keycloak, no realm component, or no hostname, NOTHING is derived: the chart then asks for the
     leaves itself. The caller fills with inst.fillPath, so an explicit componentValues value always wins.

       url    <- componentValues.keycloak.keycloak.hostname, one trailing "/" trimmed. This is the string Keycloak itself
                 advertises (KC_HOSTNAME, relativePath included in path mode), the SAME leaf inst.mcpEntryOauth builds its issuer
                 from and checked there against a live discovery document.
       realm  <- inst.platformRealm
       issuer <- url + "/realms/" + realm, no trailing slash: exactly the discovery document's `issuer`, which is the claim the
                 tokens carry, and identity-lifecycle compares it byte for byte (a request never reaches Onboarded on any
                 difference). exposure.hosts.keycloak is NOT used: it names where the gateway routes, which need not be
                 what Keycloak advertises.
     No fail: an incomplete accessRequest stops identity-lifecycle only; a fail here would stop the whole umbrella render. */}}
{{- define "inst.idlAccessRequestKeycloak" -}}
{{- $top := index . 0 -}}
{{- $components := index . 1 -}}
{{- $out := dict "derive" false "url" "" "realm" "" "issuer" "" -}}
{{- if eq (include "inst.featureEnabled" (list $top "accessRequests")) "true" -}}
{{- $kc := false -}}{{- $realm := false -}}
{{- range $m := $components -}}
{{- if and (not $m.registerOnly) (eq (include "inst.compEnabled" (list $top $m)) "true") -}}
{{- if eq $m.name "keycloak" -}}{{- $kc = true -}}{{- end -}}
{{- if eq $m.name "krateo-keycloak-realm" -}}{{- $realm = true -}}{{- end -}}
{{- end -}}
{{- end -}}
{{- $host := (include "inst.digSafe" (dict "from" (default dict $top.Values.componentValues) "path" (list "keycloak" "keycloak" "hostname") "default" "") | fromJson).v -}}
{{- if and $kc $realm (kindIs "string" $host) (or (hasPrefix "https://" $host) (hasPrefix "http://" $host)) (ne (trimSuffix "/" $host) "") -}}
{{- $url := trimSuffix "/" $host -}}
{{- $rn := include "inst.platformRealm" $top -}}
{{- $_ := set $out "derive" true -}}{{- $_ := set $out "url" $url -}}{{- $_ := set $out "realm" $rn -}}{{- $_ := set $out "issuer" (printf "%s/realms/%s" $url $rn) -}}
{{- end -}}
{{- end -}}
{{- toJson $out -}}
{{- end -}}

{{/* inst.clickhouseSubjects -- who may use the gateway's clickhouse-mcp-server, when nobody wrote it: access must be granted to
     named groups. args: (list $top $components). Returns JSON {derive: bool, groups: [..], reason}.
     derive is true when the server is served (componentValues.agentgateway-policies.mcpServersEnabled when written, else the
     clickhouse-mcp-server component is installed; and not left out of a written mcpServers list, or the chart refuses the key),
     nothing is written for it under mcpServerSubjects (an explicit entry, also null, wins WHOLE: nothing is merged into it), and a
     group can be named. reason is non-empty only when the server is served, nothing is written and nothing can be derived;
     withheld-components.yaml reports it.
     groups = EXACTLY the subjects of the administrators' audit binding (admins-read-auditrecords.yaml): each adminsGroups entry as
     written (empty means admins), once, in order. No other form is added, whatever groupsFullPath and its transition say: a name
     that is not an administrator there must not become one here, so a path is never shortened and never prefixed. A platform
     that moves to full paths lists them in adminsGroups, as for that binding. An entry the gateway's expression cannot quote is
     left out. krateo:alert-provider follows, the login of alert-provider's analysis calls, only when alert-provider is enabled. */}}
{{- define "inst.clickhouseSubjects" -}}
{{- $top := index . 0 -}}
{{- $components := index . 1 -}}
{{- $server := "clickhouse-mcp-server" -}}
{{- $out := dict "derive" false "groups" (list) "reason" "" -}}
{{- $agpVersion := "" -}}{{- $installed := false -}}{{- $alerts := false -}}
{{- range $m := $components -}}
{{- if and (not $m.registerOnly) (eq (include "inst.compEnabled" (list $top $m)) "true") -}}
{{- if eq $m.name "agentgateway-policies" -}}{{- $agpVersion = toString $m.version -}}{{- end -}}
{{- if eq $m.name $server -}}{{- $installed = true -}}{{- end -}}
{{- if eq $m.name "alert-provider" -}}{{- $alerts = true -}}{{- end -}}
{{- end -}}
{{- end -}}
{{- $cv := index (default dict $top.Values.componentValues) "agentgateway-policies" | default dict -}}
{{- $served := $installed -}}
{{- if kindIs "slice" (index $cv "mcpServersEnabled") -}}{{- $served = has $server (index $cv "mcpServersEnabled") -}}{{- end -}}
{{- if and $served (kindIs "slice" (index $cv "mcpServers")) -}}
{{- $listed := false -}}
{{- range $s := concat (index $cv "mcpServers") (index $cv "extraMcpServers" | default list) -}}
{{- if eq (toString (dig "name" "" $s)) $server -}}{{- $listed = true -}}{{- end -}}
{{- end -}}
{{- $served = $listed -}}
{{- end -}}
{{- $written := hasKey (index $cv "mcpServerSubjects" | default dict) $server -}}
{{- if and $agpVersion $served (not $written) (semverCompare ">=0.6.0" $agpVersion) -}}
{{- $groups := list -}}
{{- range $g := ($top.Values.adminsGroups | default (list "admins")) -}}
{{- $s := toString $g -}}
{{- /* a quote or a backslash would break the gateway's expression; a bare "/" names nobody */ -}}
{{- if and (trim $s) (ne (trim $s) "/") (not (contains "'" $s)) (not (contains "\\" $s)) -}}
{{- $groups = append $groups $s -}}
{{- end -}}
{{- end -}}
{{- if eq (toString (dig "jwt" "enabled" true $cv)) "false" -}}
{{- $_ := set $out "reason" "componentValues.agentgateway-policies.mcpServerSubjects.clickhouse-mcp-server is not derived: jwt.enabled is false, so the gateway reads no groups from a caller." -}}
{{- else if not $groups -}}
{{- $_ := set $out "reason" "componentValues.agentgateway-policies.mcpServerSubjects.clickhouse-mcp-server is not derived: adminsGroups names no group that can be used." -}}
{{- else -}}
{{- $_ := set $out "derive" true -}}
{{- if $alerts -}}{{- $groups = append $groups "krateo:alert-provider" -}}{{- end -}}
{{- $_ := set $out "groups" (uniq $groups) -}}
{{- end -}}
{{- end -}}
{{- toJson $out -}}
{{- end -}}

{{/* inst.idlEmailActions -- the client and the landing page of identity-lifecycle's emailed account-action links
     (accessRequest.email.clientId and .redirectUri), from what the installer KNOWS. args: (list $top $components).
     Returns JSON {derive: bool, clientId, redirectUri, reason}. reason is non-empty only when access requests are on,
     identity-lifecycle is enabled, NEITHER leaf is written and nothing can be derived; withheld-components.yaml reports it.
     It names keys, never an address.

     Keycloak refuses a redirect_uri that is not one of the client's own, and the mail then fails. So derive is true only when the
     client is certain to hold exactly the URL written here:
       - access requests are effectively on (inst.featureEnabled "accessRequests": the feature or the leaf);
       - NEITHER accessRequest.email.clientId nor .redirectUri is written in componentValues (an empty string is written). One
         written leaf is a person's own setting: filling the other one could make a mail that works today fail;
       - the platform realm component is rendered here (not registerOnly, inst.compEnabled), at a version that creates the client:
         krateo-keycloak-realm >= 0.10.0 (the version in effect, an override included; 0.9.0 and earlier have no such client);
       - that realm renders the client with the landing pages it derives itself: emailActionsClient.enabled is not false,
         emailActionsClient.redirectUris is empty (a list there replaces the derived one), parentClient.enabled is not false;
       - the portal's address is known: exposure.tls.host in path mode with TLS, else the `frontend` pin's inst.hostname under
         exposure.type=Gateway in host mode (the two sources of the consumer URLs in compositions.yaml);
       - https://<portal host> is an ORIGIN of componentValues['krateo-keycloak-realm'].parentClient.redirectUris, compared exactly:
         the realm chart gives the client <origin>/login for each of those origins (kr.originsOf), and an entry without a
         derivable origin fails the realm's render.
     clientId    <- emailActionsClient.clientId of the realm when a non-empty string, else krateo-email-actions (the realm
                    chart's own default, the same from 0.10.0 on).
     redirectUri <- https://<portal host>/login. NEVER the callback address /auth: the realm's portal client must not hold the
                    landing page, and this client holds it instead.
     No fail: an incomplete accessRequest stops identity-lifecycle only. */}}
{{- define "inst.idlEmailActions" -}}
{{- $top := index . 0 -}}
{{- $components := index . 1 -}}
{{- $out := dict "derive" false "clientId" "" "redirectUri" "" "reason" "" -}}
{{- $idl := false -}}{{- $realm := dict -}}{{- $fe := dict -}}
{{- range $m := $components -}}
{{- if and (not $m.registerOnly) (eq (include "inst.compEnabled" (list $top $m)) "true") -}}
{{- if eq $m.name "identity-lifecycle" -}}{{- $idl = true -}}{{- end -}}
{{- if eq $m.name "krateo-keycloak-realm" -}}{{- $realm = $m -}}{{- end -}}
{{- end -}}
{{- if eq $m.name "frontend" -}}{{- $fe = $m -}}{{- end -}}
{{- end -}}
{{- $cvs := default dict $top.Values.componentValues -}}
{{- $mine := dig "accessRequest" "email" dict (index $cvs "identity-lifecycle" | default dict) | default dict -}}
{{- $written := or (hasKey $mine "clientId") (hasKey $mine "redirectUri") -}}
{{- if and $idl (not $written) (eq (include "inst.featureEnabled" (list $top "accessRequests")) "true") -}}
{{- $rcv := (index $cvs "krateo-keycloak-realm" | default dict) -}}
{{- $eac := (index $rcv "emailActionsClient" | default dict) -}}
{{- $pc := (index $rcv "parentClient" | default dict) -}}
{{- $eList := index $eac "redirectUris" -}}
{{- $host := "" -}}
{{- $ex := default dict $top.Values.exposure -}}
{{- if eq (toString $ex.type) "Gateway" -}}
{{- if eq (toString ($ex.gatewayMode | default "host")) "path" -}}
{{- if dig "tls" "enabled" false $ex -}}{{- $host = toString (dig "tls" "host" "" $ex) -}}{{- end -}}
{{- else if $fe -}}
{{- $host = include "inst.hostname" (list $top $fe) -}}
{{- end -}}
{{- end -}}
{{- $origins := list -}}{{- $badEntry := false -}}
{{- range $u := (index $pc "redirectUris" | default list) -}}
{{- $o := regexFind "^[A-Za-z][A-Za-z0-9+.-]*://[^/?#]+" (toString $u) -}}
{{- if or (not $o) (contains "*" $o) -}}{{- $badEntry = true -}}{{- else -}}{{- $origins = append $origins $o -}}{{- end -}}
{{- end -}}
{{- $why := "" -}}
{{- if not $realm -}}
{{- $why = "the installer does not install the platform realm (krateo-keycloak-realm) here" -}}
{{- else if not (semverCompare ">=0.10.0" (toString $realm.version)) -}}
{{- $why = "the krateo-keycloak-realm version in effect is older than 0.10.0 and creates no client for these links" -}}
{{- else if and (hasKey $eac "enabled") (eq (toString (index $eac "enabled")) "false") -}}
{{- $why = "the realm's emailActionsClient.enabled is false" -}}
{{- else if and (kindIs "slice" $eList) (gt (len $eList) 0) -}}
{{- $why = "the realm's emailActionsClient.redirectUris names the landing pages itself" -}}
{{- else if and (hasKey $pc "enabled") (eq (toString (index $pc "enabled")) "false") -}}
{{- $why = "the realm's parentClient.enabled is false" -}}
{{- else if not $host -}}
{{- $why = "the installer does not know the portal's https address from exposure" -}}
{{- else if or $badEntry (not (has (printf "https://%s" $host) $origins)) -}}
{{- $why = "the portal's https address is not an origin of componentValues.krateo-keycloak-realm.parentClient.redirectUris, so Keycloak would refuse the landing page" -}}
{{- end -}}
{{- if $why -}}
{{- $_ := set $out "reason" (printf "accessRequest.email.clientId and accessRequest.email.redirectUri are not derived: %s. The mail is sent without a landing page." $why) -}}
{{- else -}}
{{- $cid := "krateo-email-actions" -}}
{{- $cv := index $eac "clientId" -}}
{{- if and (kindIs "string" $cv) (ne $cv "") -}}{{- $cid = $cv -}}{{- end -}}
{{- $_ := set $out "derive" true -}}{{- $_ := set $out "clientId" $cid -}}{{- $_ := set $out "redirectUri" (printf "https://%s/login" $host) -}}
{{- end -}}
{{- end -}}
{{- toJson $out -}}
{{- end -}}

{{/* inst.idlConfigRefs -- the KEYCLOAK CONFIGURATION identity-lifecycle's GroupMemberships (and, when on, its
     AgentClientRequests) must reference, DERIVED from the realm component rather than copied.
       args: (list $top $components)
       returns JSON {"gm": {"apply","derive","name","namespace"}, "acr": {...}}
                 apply   the reference is needed (see below)
                 derive  the installer writes name/namespace (the realm component is rendered)

     WHY. identity-lifecycle 0.12.0 refuses to render without groupMemberships.kog.configurationRef.{name,namespace}
     (no default), and the object it names is the KeycloakUserGroupMembershipConfiguration that krateo-keycloak-realm
     renders (0.17.0), named by the realm's own `configuration.name`, in the realm's release namespace. The same chart names EVERY
     Keycloak*Configuration from that one key, which is why agentClientRequests.kog.configurationRef (the
     KeycloakClientEnablementConfiguration) is the same pair.

     R, the realm is rendered here: the realm pin exists, is not registerOnly, and inst.compEnabled -- the same test the
     mcpServersEnabled derivation uses. It deliberately does not read inst.emitDecision: whether the objects are emitted THIS pass
     is a timing question, while a reference must not flicker with it.

     NAME  componentValues['krateo-keycloak-realm'].configuration.name when set and non-empty, else the literal `keycloak-admin`.
           The literal MIRRORS the realm chart's own default (values.yaml configuration.name, the same at every realm release
           0.7.5 to 0.17.0); the chart owner treats changing it as breaking. It is a copy, and check-chart-default-mirrors
           (.github/scripts, table MIRRORS) compares it with the pinned realm chart's default on every run, and asserts this
           literal is still here: change both together, or the gate is red.
     NS    the namespace the realm composition is rendered into: the pin's `namespace`, else namespaces.krateo -- the same
           expression the emit block uses, never a literal.

     APPLIES TO  groupMemberships.kog.configurationRef unless componentValues['identity-lifecycle'].groupMemberships.enabled
                 is explicitly false; agentClientRequests.kog.configurationRef while agentClientRequests.enabled is true
                 (one of the two flags inst.kogUrls derives allowedNamespaces from).
     R true   write NAME/NS. An explicit leaf EQUAL to the derived one is allowed; one that DIFFERS is refused, naming the leaf and both
              values. Empty string and null count as absent (a leaf must be a non-empty string to count as set).
     R false  nothing is derived. If a needed reference does not have BOTH leaves set explicitly the render is REFUSED; set explicitly,
              it is passed through. No fallback value: a copied default is a second source that drifts silently. */}}
{{- define "inst.idlConfigRefs" -}}
{{- $top := index . 0 -}}
{{- $components := index . 1 -}}
{{- $cvs := (default dict $top.Values.componentValues) -}}
{{- $idl := (index $cvs "identity-lifecycle" | default dict) -}}
{{- $rcv := (index $cvs "krateo-keycloak-realm" | default dict) -}}
{{- $realmNS := "" -}}
{{- $r := false -}}
{{- range $m := $components -}}
{{- if and (eq $m.name "krateo-keycloak-realm") (not $m.registerOnly) (eq (include "inst.compEnabled" (list $top $m)) "true") -}}
{{- $r = true -}}
{{- $realmNS = ($m.namespace | default $top.Values.namespaces.krateo) -}}
{{- end -}}
{{- end -}}
{{- $name := "keycloak-admin" -}}
{{- $cfgName := dig "configuration" "name" "" $rcv -}}
{{- if and (kindIs "string" $cfgName) (ne $cfgName "") -}}{{- $name = $cfgName -}}{{- end -}}
{{- $gmOff := and (hasKey (default dict (index $idl "groupMemberships")) "enabled") (eq (toString (dig "groupMemberships" "enabled" "" $idl)) "false") -}}
{{- $acrOn := eq (toString (dig "agentClientRequests" "enabled" false $idl)) "true" -}}
{{- $out := dict -}}
{{- range $row := list (list "gm" "groupMemberships" (not $gmOff)) (list "acr" "agentClientRequests" $acrOn) -}}
{{- $key := index $row 0 -}}{{- $feat := index $row 1 -}}{{- $apply := index $row 2 -}}
{{- $e := dict "apply" $apply "derive" false "name" "" "namespace" "" -}}
{{- if $apply -}}
{{- $ref := dig $feat "kog" "configurationRef" (dict) $idl -}}
{{- $want := dict "name" $name "namespace" $realmNS -}}
{{- $set := 0 -}}
{{- range $leaf := list "name" "namespace" -}}
{{- $v := index $ref $leaf -}}
{{- if and (kindIs "string" $v) (ne $v "") -}}
{{- $set = add1 $set -}}
{{- if and $r (ne $v (index $want $leaf)) -}}
{{- fail (printf "installer: componentValues.identity-lifecycle.%s.kog.configurationRef.%s is %q but the realm component renders the Configuration as %q (name from componentValues.krateo-keycloak-realm.configuration.name, default keycloak-admin; namespace the realm composition's). The reference is derived from the realm component: remove the identity-lifecycle value, or change the realm's configuration.name." $feat $leaf $v (index $want $leaf)) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- if $r -}}
{{- $_ := set $e "derive" true -}}{{- $_ := set $e "name" $name -}}{{- $_ := set $e "namespace" $realmNS -}}
{{- else if lt $set 2 -}}
{{- fail (printf "installer: identity-lifecycle needs the keycloak Configuration named by %s.kog.configurationRef (identity-lifecycle group memberships need a Configuration), and the realm component krateo-keycloak-realm that would render it is not installed here, so it cannot be derived. Set componentValues.identity-lifecycle.%s.kog.configurationRef.name and .namespace explicitly, or turn the feature off. There is deliberately no default." $feat $feat) -}}
{{- end -}}
{{- end -}}
{{- $_ := set $out $key $e -}}
{{- end -}}
{{- $out | toJson -}}
{{- end -}}


{{/* inst.breakGlass -- features.breakGlass: ONE SOURCE for every value break-glass, authn and agentgateway-policies must agree on.
       args: (list $top $components)
       returns JSON {"on", "prefix", "namespace", "authnSA": {"name","namespace"}, "pamHopSA": {"name","namespace"}}
       (only "on" when the feature is off). Resolved ONCE before the component loop in compositions.yaml, so a refusal fires
       whether or not break-glass is emitted this pass, and the emit blocks only WRITE what this returns.

     WHY. break-glass 0.2.158 and authn 0.74.0 each carry a copy of the group prefix and the credentials namespace. If the two
     differ, authn issues a certificate whose group no binding names (it fails closed: nobody gets access) or writes credentials
     into a namespace nobody reads, and every component reports Ready. They are therefore not two settings: the source is
     componentValues['break-glass'] (certGroupPrefix, credentialsNamespace, each with an installer SCHEMA default, so the value has
     exactly one home), and the installer writes BOTH sides from it with inst.forcePath (break-glass) and inst.forceOrClear (authn,
     whose component outlives the feature, so the OFF arm writes an explicit null). Neither chart's own default is relied on.

     ON  (features.breakGlass true), REFUSED when
           - the effective authn version is below 0.74.0 (the first chart declaring pam.*; below it componentValues.authn.pam is
             pruned and the exchange never turns on). The break-glass chart declares no krateo.io/requires-authn annotation, so
             check-chart-requires-floors cannot see this floor and it is enforced here, as the mcpServersEnabled version gate is;
           - componentValues['break-glass'].scopes is unset or empty (NO default: the chart's own default offers cluster-admin);
           - certGroupPrefix or credentialsNamespace is unset (values.yaml carries both, and that is what reaches the CR: a schema
             `default:` arrives only when values.yaml has the same key, core-provider#686, so unset means the CR was written
             without this chart's values; there is deliberately no second copy of the default here);
           - an explicit componentValues.authn.pam.credentialsNamespace or .certGroupPrefix DIFFERS from the source (an equal one
             passes, as a CR that pins what it would have been given must keep rendering).
         authn.pam.credentialsNamespace is what turns authn's exchange on, so writing it IS "forced on in the same render".
         features.breakGlass WITHOUT features.portal is NOT refused: the pin's requiresFeatures [portal] withholds break-glass, exactly as
         authn (feature portal) is not installed, and refusing it would make the feature-render sweep (one feature off from an all-on
         baseline) fail on the portal-off arm.
     OFF, REFUSED when componentValues.authn.pam.credentialsNamespace is set and non-empty: it turns the exchange on, and authn
         would write credentials into a namespace only the break-glass chart creates.

     DERIVED (never settable: the closed componentValues node does not declare them, so the Installer CR cannot carry them)
       authnSA   name: the ServiceAccount the authn chart runs as. Mirrors authn 0.74.0 templates/_helpers.tpl
                 authn.serviceAccountName = serviceAccount.name, else authn.fullname = fullnameOverride, else the release name when it
                 contains the chart's name (nameOverride, default the chart name), else <release>-<name>, each trunc 63 + trimSuffix -.
                 The release name is the composition name ($c.name, krateo.io/release-name).
                 namespace: the namespace the authn composition is rendered into: the pin's `namespace`, else namespaces.krateo --
                 the same expression the emit block (compositions.yaml) uses, never a literal.
       pamHopSA  name: <agentgateway-policies fullname>-pam-hop. Mirrors agentgateway-policies 0.8.19 templates/_helpers.tpl
                 agentgateway-policies.fullname = fullnameOverride, else nameOverride, else the chart name (release-name independent),
                 trunc 63 + trimSuffix -. The `-pam-hop` suffix is the break-glass chart's own stated form ("<gateway release
                 fullname>-pam-hop", pamHop.serviceAccount.name in its values.yaml): agentgateway-policies 0.8.19 renders no such
                 ServiceAccount yet (its pamHop is declared ahead of the chart), so binding RBAC to it before it exists is intended.
                 namespace: that composition's namespace, as above. Nothing of agentgateway-policies is set or touched here.
     MIRRORED LITERALS (chart default or template text copied here; register them in check-chart-default-mirrors when it lands):
       `-pam-hop` (break-glass values.yaml pamHop.serviceAccount.name, expected form) and the two fullname algorithms above. */}}
{{- define "inst.breakGlass" -}}
{{- $top := index . 0 -}}
{{- $components := index . 1 -}}
{{- $cvs := (default dict $top.Values.componentValues) -}}
{{- $bg := (index $cvs "break-glass" | default dict) -}}
{{- $authnCV := (index $cvs "authn" | default dict) -}}
{{- $pam := (dig "pam" (dict) $authnCV) -}}
{{- $on := eq (include "inst.featureEnabled" (list $top "breakGlass")) "true" -}}
{{- if not $on -}}
{{- $own := dig "credentialsNamespace" "" $pam -}}
{{- if and (kindIs "string" $own) (ne $own "") -}}
{{- fail (printf "installer: componentValues.authn.pam.credentialsNamespace is %q but features.breakGlass is false. authn's break-glass exchange is turned on by features.breakGlass, which writes this leaf from componentValues['break-glass'].credentialsNamespace. Set on its own it would make authn create credential Secrets in a namespace that only the break-glass chart creates, and nothing here would have created it. Turn features.breakGlass on, or remove the authn value." $own) -}}
{{- end -}}
{{- dict "on" false | toJson -}}
{{- else -}}
{{- $scopes := index $bg "scopes" -}}
{{- if or (not (kindIs "slice" $scopes)) (eq (len $scopes) 0) -}}
{{- fail "installer: features.breakGlass is true but componentValues['break-glass'].scopes is unset or empty. The scopes are what a grant may ask for, and the chart's own default offers cluster-admin, so there is deliberately no installer default: the operator must choose them (each a name and exactly one of clusterRole or role{namespace,name})." -}}
{{- end -}}
{{- $src := dict "certGroupPrefix" "" "credentialsNamespace" "" -}}
{{- range $leaf := (list "certGroupPrefix" "credentialsNamespace") -}}
{{- $v := index $bg $leaf -}}
{{- if or (not (kindIs "string" $v)) (eq $v "") -}}
{{- fail (printf "installer: features.breakGlass is true but componentValues['break-glass'].%s is unset or empty. It is the one source of this value for break-glass and authn, and chart/values.yaml carries it (the schema's `default:` does not reach the CR by itself: core-provider builds the composition CRD from values.yaml), so an unset leaf means the CR was written without this chart's values. Set it explicitly (the chart's own default is the value in values.yaml)." $leaf) -}}
{{- end -}}
{{- $_ := set $src $leaf $v -}}
{{- end -}}
{{- range $leaf := (list "certGroupPrefix" "credentialsNamespace") -}}
{{- $v := dig $leaf "" $pam -}}
{{- if and (kindIs "string" $v) (ne $v "") (ne $v (index $src $leaf)) -}}
{{- fail (printf "installer: componentValues.authn.pam.%s is %q but componentValues['break-glass'].%s is %q. features.breakGlass writes authn's value from the break-glass one, because the two must be byte-identical (otherwise authn issues certificates no binding names, or writes credentials where nothing reads them) and two sources are how one of them drifts. Remove the authn value, or change the break-glass one." $leaf $v $leaf (index $src $leaf)) -}}
{{- end -}}
{{- end -}}
{{- $authn := dict -}}
{{- $agp := dict -}}
{{- range $m := $components -}}
{{- if eq $m.name "authn" -}}{{- $authn = $m -}}{{- end -}}
{{- if eq $m.name "agentgateway-policies" -}}{{- $agp = $m -}}{{- end -}}
{{- end -}}
{{- if or (not (get $authn "name")) (not (get $agp "name")) -}}
{{- fail "installer: features.breakGlass derives ServiceAccount references from the authn and agentgateway-policies pins, and one of them is not a pinned component." -}}
{{- end -}}
{{- if not (semverCompare ">=0.74.0" (toString $authn.version)) -}}
{{- fail (printf "installer: features.breakGlass needs authn 0.74.0 or later (the first chart that declares pam.*); the effective authn version is %s, where componentValues.authn.pam is pruned and the exchange would never turn on." (toString $authn.version)) -}}
{{- end -}}
{{- /* authn: serviceAccount.name, else fullname (fullnameOverride, else the release name when it contains the chart name, else release-chart). */ -}}
{{- $authnRelease := toString $authn.name -}}
{{- $authnChart := (dig "nameOverride" "" $authnCV) | default ($authn.chart | default $authn.name) | toString -}}
{{- $authnFull := "" -}}
{{- if (dig "fullnameOverride" "" $authnCV) -}}
{{- $authnFull = (dig "fullnameOverride" "" $authnCV) | toString | trunc 63 | trimSuffix "-" -}}
{{- else if contains $authnChart $authnRelease -}}
{{- $authnFull = $authnRelease | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- $authnFull = printf "%s-%s" $authnRelease $authnChart | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- $authnSAName := (dig "serviceAccount" "name" "" $authnCV) | default $authnFull -}}
{{- /* agentgateway-policies: fullnameOverride, else nameOverride, else the chart name. */ -}}
{{- $agpCV := (index $cvs "agentgateway-policies" | default dict) -}}
{{- $agpName := (dig "nameOverride" "" $agpCV) | default ($agp.chart | default $agp.name) | toString | trunc 63 | trimSuffix "-" -}}
{{- $agpFull := (dig "fullnameOverride" "" $agpCV) | default $agpName | toString | trunc 63 | trimSuffix "-" -}}
{{- dict "on" true "prefix" (index $src "certGroupPrefix") "namespace" (index $src "credentialsNamespace")
     "authnSA" (dict "name" $authnSAName "namespace" ($authn.namespace | default $top.Values.namespaces.krateo))
     "pamHopSA" (dict "name" (printf "%s-pam-hop" $agpFull) "namespace" ($agp.namespace | default $top.Values.namespaces.krateo))
   | toJson -}}
{{- end -}}
{{- end -}}

{{/* ---------------------------------------------------------------------------------------
     inst.announcements -- the ONE place that says whether announcements is rendered on this
     install and in which namespace its RESTActions live.
     args: (list $top $components). Returns JSON {on: bool, namespace: string}.

     on = the component is in the list, is not registerOnly and inst.compEnabled -- the
     same predicate as the mcpServersEnabled / builder-gate derivations (#1854), so the page
     slots never point at RESTActions that no composition will create. namespace = the
     operator's componentValues.announcements.platformNamespace, else namespaces.krateo: the
     namespace the chart renders the RESTActions into (its platformNamespace), so the slots
     and the chart cannot disagree. Read from the operator's own values, not from $spec.
     --------------------------------------------------------------------------------------- */}}
{{- define "inst.announcements" -}}
{{- $top := index . 0 -}}{{- $components := index . 1 -}}
{{- $on := false -}}
{{- range $m := $components }}{{- if and (eq $m.name "announcements") (not $m.registerOnly) (eq (include "inst.compEnabled" (list $top $m)) "true") }}{{- $on = true }}{{- end }}{{- end -}}
{{- $ns := dig "announcements" "platformNamespace" "" (default dict $top.Values.componentValues) -}}
{{- dict "on" $on "namespace" ($ns | default $top.Values.namespaces.krateo) | toJson -}}
{{- end }}

{{/* inst.reservedNames -- the platform's own component names, for blueprint-rollout's `reservedNames`.
     args: (list $top)  ->  JSON list of names, sorted.

     WHY DERIVED. blueprint-rollout refuses a blueprint record whose name equals a platform component.
     The list used to be a literal an operator pasted into their values file; it went stale on every
     release that added, removed or retired a component, and nothing detected it -- a new component
     was simply not reserved.

     SOURCE: inst.componentsYaml, the EFFECTIVE component list, which reads files/component-pins.min.yaml
     (the only pins file in the packaged chart; the annotated one is .helmignore'd) and adds appended
     entries. EXCLUDED: tier "catalog" (registerOnly blueprints a tenant may legitimately re-name).
     Tiers present in the pins today: platform, observability. */}}
{{- define "inst.reservedNames" -}}
{{- $top := index . 0 -}}
{{- $names := list -}}
{{- range $c := (include "inst.componentsYaml" $top | fromYaml).components -}}
{{- if ne (toString $c.tier) "catalog" -}}{{- $names = append $names (toString $c.name) -}}{{- end -}}
{{- end -}}
{{- $names | uniq | sortAlpha | toJson -}}
{{- end -}}

{{- define "inst.componentValuesResolved" -}}
{{- $top := . -}}
{{- $cv := deepCopy (default dict $top.Values.componentValues) -}}
{{- $ns := $top.Values.namespaces.krateo -}}
{{- $known := dict -}}
{{- range $c := (include "inst.componentsYaml" $top | fromYaml).components -}}
{{- $_ := set $known (toString $c.name) true -}}
{{- end -}}
{{/* keycloak-config-kog's derived baseUrl, tokenEndpoint and auth.bootstrap.namespace USED TO BE
     FILLED HERE, "only if absent". They are now derived in compositions.yaml with inst.forcePath, and
     the move is a BUG FIX rather than a tidy-up.

     THIS HELPER IS CALLED FROM TWO PLACES: the fresh-install CR (self-bootstrap.yaml) and
     inst.componentValuesPatch below, which is the merge patch applied on EVERY upgrade. So anything
     filled here is WRITTEN INTO THE INSTALLER CR, becomes an explicit operator value, and the "only
     if absent" guard never fires again for that cluster. A derivation placed here is frozen at first
     install.

     keycloak-provider-kog measured it on krateo-057: the CR carries both URLs WITHOUT /keycloak, and
     a render with 057's values reproduced it while the control -- the same render with those two keys
     deleted -- produced the correct /keycloak form. So #968's relativePath derivation was right and
     unreachable on every existing cluster.

     forcePath in compositions.yaml runs BEFORE the componentValues merge, and that merge uses `merge`
     rather than `mergeOverwrite`, so the destination wins: the stale persisted keys are overridden at
     render and no componentValuesUnset is needed anywhere.

     DO NOT ADD A FILL-IF-ABSENT DERIVATION HERE. If a value must be computed, compute it at render in
     compositions.yaml. This helper is for resolving what the OPERATOR set, plus the explicit nulls
     componentValuesUnset needs -- not for installer-computed wiring. */}}
{{- $cv | toJson -}}
{{- end -}}

{{/* ---------------------------------------------------------------------------------------
     inst.componentsPatchList — the effective components list with PIN-OWNED KEYS REMOVED from
     pinned entries, for writing back to the Installer CR.

     WHY THIS EXISTS. The self-bootstrap merge-patches the effective `components` list onto the live
     CR so chart-side pins reach the cluster. Writing pin-owned keys into that list is what froze
     krateo-057 on 2026-11-18: the CR's spec.components arrives as .Values.components on the next
     render, so a `namespace` that the PINS FILE decided came back through the OVERRIDE path and hit
     a guard meant for per-cluster overrides. The guard is no longer fatal, but the cause is here:
     the CR should hold what a CLUSTER overrides, never a copy of what the pin already decides.

     This was the acmp session's diagnosis, and their argument for fixing the writer rather than
     only relaxing the reader is the reason this helper exists: with a stale copy in the CR, ANY
     later change to a pin-owned field collides with it. Remove the copy and the collision cannot
     occur, whatever the reader does.

     PINNED ENTRIES ONLY. An appended registerOnly catalog blueprint keeps its namespace and
     readerGroups, because for those the CR is the ONLY source -- stripping them would delete a
     cluster's own configuration. The discriminator is presence in files/component-pins.min.yaml. */}}
{{/* ---------------------------------------------------------------------------------------
     inst.ignoredPinOwnedOverrides — the pin-owned keys that .Values.components tried to set on a
     PINNED component, and which the merge therefore ignored. Returned as a JSON map of
     "<component>.<key>" -> the ignored value.

     WHY THIS EXISTS. As of 2026-11-18 a pin-owned key on a pinned component is IGNORED rather than
     refused, because refusing froze krateo-057 (chart-inspector HTTP 500, unclearable by rollback).
     Ignoring is right for the render -- but an ignored override with no trace is the same failure
     class as the Installer CRD silently PRUNING an undeclared key: someone sets a namespace, every
     tool reports success, and the value never takes effect. That class has cost this repo four
     separate releases.

     This was the acmp session's point, made immediately after they had talked me out of the
     refuse-on-mismatch design. Inert for the render, visible in the report.

     THE EXPECTED CASE IS NOT REPORTED, and that distinction is the whole design. The self-bootstrap
     writes pin-owned keys into the CR on any chart that predates inst.componentsPatchList, and the
     CR comes back as .Values.components -- so an ECHO of the pin's own value is the machine talking
     to itself and says nothing to an operator. Only a value that DISAGREES with the pin represents
     an intent that did not take effect, and only that is worth a line. Otherwise this report would
     be full on every cluster for one pass after an upgrade and read as noise. */}}
{{- define "inst.ignoredPinOwnedOverrides" -}}
{{- $top := . -}}
{{- $pins := dict -}}
{{- range $c := (($top.Files.Get "files/component-pins.min.yaml" | fromYaml).components | default list) -}}
{{- $_ := set $pins (toString $c.name) $c -}}
{{- end -}}
{{- $ignored := dict -}}
{{- range $o := ($top.Values.components | default list) -}}
{{- if and (kindIs "map" $o) (hasKey $o "name") -}}
{{- $pin := index $pins (toString $o.name) -}}
{{- if $pin -}}
{{- range $k := (list "namespace" "readerGroups") -}}
{{- if hasKey $o $k -}}
{{- $want := index $o $k -}}
{{- $have := (get $pin $k) -}}
{{- if ne (toString $want) (toString ($have | default "")) -}}
{{- $_ := set $ignored (printf "%s.%s" (toString $o.name) $k) (toString $want) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- /* expose: true on a component that has no public address by default: nothing to publish. */ -}}
{{- if and (eq (toString $o.expose) "true") (not $pin.expose) -}}{{- $_ := set $ignored (printf "%s.expose" (toString $o.name)) "true" -}}{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- $ignored | toJson -}}
{{- end -}}


{{- define "inst.componentsPatchList" -}}
{{- $top := . -}}
{{- $pinned := dict -}}
{{- range $c := (($top.Files.Get "files/component-pins.min.yaml" | fromYaml).components | default list) -}}
{{- $_ := set $pinned (toString $c.name) true -}}
{{- end -}}
{{- $out := list -}}
{{- range $c := (include "inst.componentsYaml" $top | fromYaml).components -}}
{{- if hasKey $pinned (toString $c.name) -}}
{{- $clean := dict -}}
{{- range $k, $v := $c -}}
{{- /* multiInstance is PIN-OWNED like namespace/readerGroups, and is not written to the CR either: the chart reads it from the pins
       file, the CR has no use for it, and carrying it would change the CR of every cluster that never uses extra instances. */ -}}
{{- if not (or (eq $k "namespace") (eq $k "readerGroups") (eq $k "multiInstance")) -}}{{- $_ := set $clean $k $v -}}{{- end -}}
{{- end -}}
{{- $out = append $out $clean -}}
{{- else -}}
{{- $out = append $out $c -}}
{{- end -}}
{{- end -}}
{{- $out | toJson -}}
{{- end -}}


{{- define "inst.componentValuesPatch" -}}
{{- /* Builds components-patch.json's componentValues, turning every componentValuesUnset path into
       an EXPLICIT NULL so the RFC-7386 merge patch DELETES it. An omitted key is PRESERVED by that
       patch, and the schema types these fields so a literal null cannot be written in values — so
       without this, a componentValues key can be set and changed and never removed.

       IT CREATES THE INTERMEDIATE MAPS RATHER THAN REQUIRING THEM. The first version walked the
       path and emitted a null only if every parent was ALREADY PRESENT in .Values.componentValues.
       That made the feature useless in the ONLY sequence that occurs: an operator removes the key
       from the values file, discovers on the next roll that the live CR still carries it (because
       omission preserves), and THEN adds the unset — by which point the parent is gone from values,
       the walk fails, and no null is emitted. MEASURED on krateo-057 at 0.3.524:
       componentValuesUnset: [authn.env] with componentValues.authn absent from the values produced
       NO null, and the CR kept {"env":{"AUTHN_DEBUG":"false","AUTHN_DUMP_ENV":"false"}}.

       Deleting an already-absent key is a no-op under RFC-7386, so emitting the null
       unconditionally stays idempotent — re-running a values file after the unset has taken effect
       remains safe, which was the property the existence guard was protecting.

       WITH THE LIVE INSTALLER OBJECT AT HAND (a helm upgrade that reaches the cluster) only what is there is cleared. A merge patch
       creates every parent it names, so a null under a parent that does not exist leaves that parent behind as {}, and the component
       whose values gained the {} gets a new Helm revision for nothing. So:
         - the key is not in the live object: nothing is written for it;
         - the key is there: it is cleared, and a parent that this empties goes with it, up to but never including the component itself;
         - a parent that was empty before stays as it is.
       A second run therefore changes nothing. Without a live object (helm template, a first installation) the null is written as before:
       a rendered patch must still work on a platform that nobody could look at.

       THE FIRST SEGMENT IS TYPO-GUARDED, and it has to be. Creating intermediates means a typo
       would mint a componentValues entry for a component that does not exist — and
       componentValues is `additionalProperties: false` and typed per component in the Installer
       CRD, so the API server would REJECT THE WHOLE PATCH. One mistyped unset would therefore
       break every componentValues update rather than just its own. So an unknown component name
       fails the render loudly, exactly as an unknown name does in inst.componentsYaml. */}}
{{- $top := . -}}
{{- $cv := (include "inst.componentValuesResolved" $top) | fromJson -}}
{{- $known := dict -}}
{{- range $c := (include "inst.componentsYaml" $top | fromYaml).components -}}
{{- $_ := set $known (toString $c.name) true -}}
{{- end -}}
{{- $live := include "inst.liveComponentValues" $top | fromJson -}}
{{- range $path := (default list $top.Values.componentValuesUnset) -}}
{{- $segs := splitList "." $path -}}
{{- if lt (len $segs) 2 -}}
{{- fail (printf "componentValuesUnset[%s]: a path needs at least <component>.<key>; unsetting a whole component is not supported, because componentValues is required per component" $path) -}}
{{- end -}}
{{- $comp := first $segs -}}
{{- if not (hasKey $known $comp) -}}
{{- fail (printf "componentValuesUnset[%s]: '%s' is not a known component. Creating its entry would mint a componentValues key the Installer CRD rejects (additionalProperties: false), breaking EVERY componentValues update, not just this one. Check the spelling against files/component-pins.yaml." $path $comp) -}}
{{- end -}}
{{- if $live.found -}}
{{- include "inst.clearLive" (dict "patch" $cv "live" $live.values "required" $live.required "segs" $segs) -}}
{{- else -}}
{{- include "inst.setNull" (dict "patch" $cv "segs" $segs) -}}
{{- end -}}
{{- end -}}
{{- $cv | toJson -}}
{{- end -}}

{{/* inst.setNull -- writes null at SEGS in PATCH and creates the maps on the way. Mutates PATCH, prints nothing. */}}
{{- define "inst.setNull" -}}
{{- $cur := .patch -}}
{{- range $seg := (initial .segs) -}}
{{- if not (and (hasKey $cur $seg) (kindIs "map" (index $cur $seg))) -}}
{{- $_ := set $cur $seg dict -}}
{{- end -}}
{{- $cur = index $cur $seg -}}
{{- end -}}
{{- $_ := set $cur (last .segs) nil -}}
{{- end -}}

{{/* inst.hasMapAt -- "true" when every step of SEGS in IN is a map and, if KEY is given, the last one holds KEY. */}}
{{- define "inst.hasMapAt" -}}
{{- $cur := .in -}}
{{- $ok := true -}}
{{- range $seg := .segs -}}
{{- if and $ok (hasKey $cur $seg) (kindIs "map" (index $cur $seg)) -}}{{- $cur = index $cur $seg -}}{{- else -}}{{- $ok = false -}}{{- end -}}
{{- end -}}
{{- if and $ok (or (not (hasKey . "key")) (hasKey $cur .key)) -}}true{{- end -}}
{{- end -}}

{{/* inst.writesAt -- "true" when the map at SEGS of IN holds anything but nulls. Only clearing, or not there at all: "". */}}
{{- define "inst.writesAt" -}}
{{- if eq (include "inst.hasMapAt" (dict "in" .in "segs" .segs)) "true" -}}
{{- $cur := .in -}}
{{- range $seg := .segs -}}{{- $cur = index $cur $seg -}}{{- end -}}
{{- $writes := false -}}
{{- range $v := $cur -}}{{- if not (kindIs "invalid" $v) -}}{{- $writes = true -}}{{- end -}}{{- end -}}
{{- if $writes -}}true{{- end -}}
{{- end -}}
{{- end -}}

{{/* inst.dropKey -- takes the key at SEGS out of IN, if it is there. Mutates IN, prints "empty" when the map that held it is empty now. */}}
{{- define "inst.dropKey" -}}
{{- if eq (include "inst.hasMapAt" (dict "in" .in "segs" (initial .segs) "key" (last .segs))) "true" -}}
{{- $cur := .in -}}
{{- range $seg := (initial .segs) -}}{{- $cur = index $cur $seg -}}{{- end -}}
{{- $_ := unset $cur (last .segs) -}}
{{- if not $cur -}}empty{{- end -}}
{{- end -}}
{{- end -}}

{{/* inst.clearLive -- clears SEGS in PATCH for the object LIVE, as inst.componentValuesPatch describes. Both are mutated: LIVE becomes what
     the object holds afterwards, so the next path under the same parent sees it. Prints nothing. */}}
{{- define "inst.clearLive" -}}
{{- $patch := .patch -}}
{{- $live := .live -}}
{{- $required := .required -}}
{{- $at := .segs -}}
{{- $there := eq (include "inst.hasMapAt" (dict "in" $live "segs" (initial $at) "key" (last $at))) "true" -}}
{{- $more := true -}}
{{- range $i := until (sub (len .segs) 1 | int) -}}
{{- if $more -}}
{{- /* a value of ours for the same key goes too: an unset wins over a value. A map of the patch that only held this key goes with it. */ -}}
{{- $patchEmpty := include "inst.dropKey" (dict "in" $patch "segs" $at) -}}
{{- $patchHas := eq (include "inst.writesAt" (dict "in" $patch "segs" (initial $at))) "true" -}}
{{- $liveEmpty := "" -}}
{{- if $there -}}{{- $liveEmpty = include "inst.dropKey" (dict "in" $live "segs" $at) -}}{{- end -}}
{{- $upNext := and (gt (len $at) 2) (not (hasKey $required (join "." (initial $at)))) (or (eq $patchEmpty "empty") (not $patchHas)) -}}
{{- if and $there (not (and $upNext (eq $liveEmpty "empty"))) -}}
{{- include "inst.setNull" (dict "patch" $patch "segs" $at) -}}
{{- $more = false -}}
{{- else if not (and $upNext (or $there (eq $patchEmpty "empty"))) -}}
{{- $more = false -}}
{{- end -}}
{{- $at = initial $at -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/* inst.addMissing -- copies what TO lacks from FROM, map by map. Not sprig's merge: that skips values like false and "", and the key
     would count as absent. Mutates TO, prints nothing. */}}
{{- define "inst.addMissing" -}}
{{- $to := .to -}}
{{- range $k, $v := .from -}}
{{- if not (hasKey $to $k) -}}
{{- $_ := set $to $k $v -}}
{{- else if and (kindIs "map" $v) (kindIs "map" (index $to $k)) -}}
{{- include "inst.addMissing" (dict "to" (index $to $k) "from" $v) -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/* inst.liveComponentValues -- {"found": bool, "values": componentValues of the live Installer object, "required": the steps of
     componentValuesUnset that the Installer's schema requires; such a parent stays even when it is empty, or the patch is refused}. Every served version is read and
     the answers are merged: a version whose schema doesn't know a key hides it, and the key would come back with the next version.
     Only "not found" counts as absent; any other error of the lookup fails the render. */}}
{{- define "inst.liveComponentValues" -}}
{{- $found := false -}}
{{- $values := dict -}}
{{- $required := dict -}}
{{- $crd := lookup "apiextensions.k8s.io/v1" "CustomResourceDefinition" "" "installers.composition.krateo.io" -}}
{{- if and $crd (hasKey $crd "spec") -}}
{{- range $v := ($crd.spec.versions | default list) -}}
{{- if $v.served -}}
{{- range $path := (default list $.Values.componentValuesUnset) -}}
{{- $node := dig "schema" "openAPIV3Schema" "properties" "spec" "properties" "componentValues" (dict) $v -}}
{{- $at := list -}}
{{- range $seg := (splitList "." $path) -}}
{{- $at = append $at $seg -}}
{{- if has $seg (default list $node.required) -}}{{- $_ := set $required (join "." $at) true -}}{{- end -}}
{{- $node = dig "properties" $seg (dict) $node -}}
{{- end -}}
{{- end -}}
{{- $cr := lookup (printf "composition.krateo.io/%s" $v.name) "Installer" $.Values.namespaces.krateo "installer" -}}
{{- if and $cr (hasKey $cr "spec") -}}
{{- $found = true -}}
{{- include "inst.addMissing" (dict "to" $values "from" ($cr.spec.componentValues | default dict | toJson | fromJson)) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- dict "found" $found "values" $values "required" $required | toJson -}}
{{- end -}}

{{/*
inst.subAgents — DERIVE the agentgateway's A2A delegation-target list from the pinned components.

Args: (list $top $components)
Returns: a YAML list of {name, port, subjects}, or "" when nothing qualifies.

EXTRACTED FROM compositions.yaml SO IT CAN BE TESTED AT ALL. The derivation needs no `lookup` —
only $components, $top.Values.componentValues and inst.featureEnabled — but it used to sit inline in
compositions.yaml, and THAT FILE IS lookup-GATED (line 37 reads the live CRD list). `helm template`
disables lookup, so the file renders ZERO composition objects and the derivation could not be
exercised locally in any way. As a named helper it is reachable from a probe chart by plain render.

The orchestrator's own route name comes from the pin's `agentName`, defaulting to "autopilot" so
every pin that does not set it renders byte-identically. With TWO orchestrators pinned side by side
(krateo-autopilot frozen at 0.7.3 and agentiko 0.8.0 during the rename) a literal emitted the SAME
name twice: one duplicate entry and NO route for the second agent.

A non-orchestrator agent is routed by its `agentName` when set, else its chart name, else
the component name. agentName was previously read for ORCHESTRATORS ONLY, so a non-orchestrator
that sets it was silently routed under the wrong name -- nightly-review's Agent object is
`nightly-review-agent` while its component and chart are both `nightly-review`, so its route
would have pointed at a Service that does not exist.
*/}}
{{/*
inst.agentObjectName — the ONE derivation of the kagent Agent OBJECT name a component produces.
Args: (list $comp). Returns the bare name.

WHY THIS IS A HELPER AND NOT AN EXPRESSION. It was an expression, written out twice: once in
inst.subAgents (the agentgateway route) and once inline in compositions.yaml (the orchestrator's
auto-derived A2A fleet). #893 fixed ONE of them to read `agentName` and left the other, and the
divergence took 057's whole umbrella to Ready=False for over three hours: the route pointed at
`nightly-review-agent` while the fleet entry said `nightly-review`, so kagent refused to compile
the orchestrator with `Agent.kagent.dev "nightly-review" not found`. Every other fleet member
carries the `-agent` suffix; nightly-review is the only component whose Agent object name differs
from both its component name and its chart name, so it is the only one that could expose this.

The precedence is agentName, then chart, then component name. `default` is
`default <fallback> <value>`, so the nesting reads inside-out.
*/}}
{{- define "inst.agentObjectName" -}}
{{- $comp := index . 0 -}}
{{- default (default $comp.name $comp.chart) $comp.agentName -}}
{{- end -}}

{{/*
inst.fleetAgents — an orchestrator's AUTO-DERIVED A2A sub-agent fleet: every feature-enabled
non-orchestrator `agent` component, under the name its Agent object actually has.
Args: (list $top $components). Returns `agents: <yaml list of {name}>`, so the caller does
(include "inst.fleetAgents" (list $top $components) | fromYaml).agents.

EXTRACTED FROM compositions.yaml 2026-11-14, for the same reason inst.subAgents and
inst.platformRoutes were: that file LISTs every CRD with `lookup` at its head, `helm template`
DISABLES lookup, so it renders ZERO composition objects and nothing in it can be exercised by a
plain render. The derivation was therefore untestable where it lived.

AND IT WAS WORSE THAN UNTESTABLE. check-subagents could not reach it, so the gate carried its own
INLINE COPY of the derivation to test instead. That copy drifted in two ways at once: it kept the
old name expression, and it gated on inst.featureEnabled where the chart gates on
inst.compEnabled, which also honours alsoFeatures. So the gate was green on a component the chart
would have included and a name the chart would not have produced. A test that restates the rule
agrees with itself and proves nothing about the shipped code.
*/}}
{{- define "inst.fleetAgents" -}}
{{- $top := index . 0 -}}
{{- $components := index . 1 -}}
agents:
{{- range $comp := $components }}
{{- if and $comp.agent (not $comp.orchestrator) (eq (include "inst.compEnabled" (list $top $comp)) "true") }}
  - name: {{ include "inst.agentObjectName" (list $comp) }}
{{- end }}
{{- end }}
{{- end -}}

{{- define "inst.subAgents" -}}
{{- $top := index . 0 -}}
{{- $components := index . 1 -}}
{{- $subAgents := list -}}
{{- range $comp := $components }}
{{- if and $comp.agent (eq (include "inst.compEnabled" (list $top $comp)) "true") }}
{{- if $comp.orchestrator }}
{{- $ap := dig $comp.name dict (default dict $top.Values.componentValues) }}
{{- $subAgents = append $subAgents (dict "name" (default "autopilot" $comp.agentName) "port" 8080 "subjects" (dict "anyAuthenticated" true)) }}
{{- /* A sub-agent's route is contributed ONLY by the orchestrator that OWNS its Agent object.
       `owned: false` means another release owns it, so contributing the route here would emit the
       SAME name twice while two orchestrators are pinned side by side — k8s-agent and helm-agent
       each appearing once per orchestrator. `owned` is absent on every pin today and the charts
       default it to true, so `(ne ... false)` keeps the single-orchestrator render identical. */ -}}
{{- if and (dig "agents" "k8s" "enabled" false $ap) (ne (dig "agents" "k8s" "owned" true $ap) false) }}{{- $subAgents = append $subAgents (dict "name" "k8s-agent" "port" 8080 "subjects" (dict "anyAuthenticated" true)) }}{{- end }}
{{- if and (dig "agents" "helm" "enabled" false $ap) (ne (dig "agents" "helm" "owned" true $ap) false) }}{{- $subAgents = append $subAgents (dict "name" "helm-agent" "port" 8080 "subjects" (dict "anyAuthenticated" true)) }}{{- end }}
{{- else }}
{{- $subAgents = append $subAgents (dict "name" (include "inst.agentObjectName" (list $comp)) "port" 8080 "subjects" (dict "anyAuthenticated" true)) }}
{{- end }}
{{- end }}
{{- end }}
{{- if gt (len $subAgents) 0 }}{{- toYaml $subAgents -}}{{- end }}
{{- end -}}

{{/* inst.mcpEntryLegacyOwned -- the builder-gate extraMcpServers names that earlier values.yaml seeded
     literally. They stay "owned" so a CR still holding them is filtered even after an instance is
     removed from builder-gate's instances. Consumed by compositions.yaml. */}}
{{- define "inst.mcpEntryLegacyOwned" -}}
- builder-gate-blueprint-builder
- builder-gate-controller-builder
- builder-gate-portal-builder
{{- end -}}

{{/* inst.platformRealm — the realm the portal signs into: componentValues.krateo-keycloak-realm.realm.name,
     default krateo. The one place that default is written. args: $top. */}}
{{- define "inst.platformRealm" -}}
{{- $r := dig "krateo-keycloak-realm" "realm" "name" "krateo" (default dict .Values.componentValues) -}}
{{- if $r -}}{{- $r -}}{{- else -}}krateo{{- end -}}
{{- end -}}

{{/* inst.keycloakRealmPrefixes — THE rule for which Keycloak paths may be published for ONE realm on
     ONE host. args: (list $top $realm). Returns YAML {relativePath, paths}. It takes the realm as an
     ARGUMENT and never assumes the platform realm, so the platform route (gatewayPathsFrom:
     keycloakRealm) and every exposure.additionalRealmHosts host share one rule.
       paths = [<relativePath>/realms/<realm>/, <relativePath>/resources/]
     /admin is deliberately never emitted, and neither is bare /realms/ (it would also expose the
     MASTER realm's sign-in and token endpoints, so admin passwords could be tried with /admin
     unrouted). Trailing slashes make each prefix an element boundary, so /keycloak/realmsx and
     /keycloak/realms/krateox cannot match. No rewrite: Keycloak serves under relativePath.
     relativePath comes from componentValues.keycloak.keycloak.http.relativePath, NORMALISED with
     trimSuffix "/": Keycloak's own default is `/` and someone may write `/keycloak/`; unnormalised
     those give `//realms/<realm>/` or `/keycloak//realms/<realm>/`, prefixes that can never match,
     so the route would be silently unreachable. `/` becomes "" (the host-mode norm). The empty
     relativePath guard is the CALLER's: it is an error in path mode, normal in host mode. */}}
{{- define "inst.keycloakRealmPrefixes" -}}
{{- $top := index . 0 -}}{{- $realm := index . 1 -}}
{{- $cv := default dict $top.Values.componentValues -}}
{{- $rp := trimSuffix "/" (dig "keycloak" "keycloak" "http" "relativePath" "" $cv) -}}
{{- dict "relativePath" $rp "paths" (list (printf "%s/realms/%s/" $rp $realm) (printf "%s/resources/" $rp)) | toYaml -}}
{{- end -}}

{{/* inst.keycloakPlatformRealmOnly -- "true" when exposure.keycloakPlatformRealmOnly is set, the
     cluster is host mode (gatewayMode != path; path mode has its own guard in inst.platformRoutes)
     and features.keycloak is on. "" otherwise. args: $top. The ONE definition of when the host-mode
     platform keycloak route is narrowed to the platform realm. */}}
{{- define "inst.keycloakPlatformRealmOnly" -}}
{{- $top := . -}}
{{- $x := default dict $top.Values.exposure -}}
{{- if and $x.keycloakPlatformRealmOnly (ne ($x.gatewayMode | default "host") "path") (eq (include "inst.featureEnabled" (list $top "keycloak")) "true") -}}true{{- end -}}
{{- end -}}

{{/* inst.keycloakPlatformHostPaths -- the path prefixes the PLATFORM Keycloak host routes when
     exposure.keycloakPlatformRealmOnly narrows it (httproutes.yaml). args: $top. Returns YAML
     {realms, paths}. realms = the platform realm, then -- only when features.keycloakUpstreamRealm is
     on and componentValues.keycloak-upstream-realm.realm.name is set -- that component's realm. That
     realm is reached on the SAME public host (by browsers and by Keycloak itself), so it is derived
     from the component's own realm name and nobody sets a second key. paths = the prefixes of every
     realm in `realms` from inst.keycloakRealmPrefixes (the one rule), de-duplicated in order, so
     /resources/ appears once. A realm equal to the platform realm is not added twice. "master" is the
     admin realm: naming it here is a render failure, never a quiet route (same posture as
     exposure.additionalRealmHosts). Component off, name unset: exactly the platform realm's two
     prefixes, as before. A realm that has its own host in exposure.additionalRealmHosts (inst.realmHosts, the
     validated list, compared by the same realm name) is routed ONLY there and is left out here: one realm is
     published on one origin. */}}
{{- define "inst.keycloakPlatformHostPaths" -}}
{{- $top := . -}}
{{- $platform := include "inst.platformRealm" $top -}}
{{- $realms := list $platform -}}
{{- if eq (include "inst.featureEnabled" (list $top "keycloakUpstreamRealm")) "true" -}}
{{- $up := toString (dig "keycloak-upstream-realm" "realm" "name" "" (default dict $top.Values.componentValues)) -}}
{{- if eq $up "master" -}}{{- fail "componentValues.keycloak-upstream-realm.realm.name is \"master\", the Keycloak admin realm. The platform Keycloak host routes the realms of the platform and of keycloak-upstream-realm; routing master would put the admin sign-in and token endpoints on a public host." -}}{{- end -}}
{{- $own := false -}}
{{- range $h := (include "inst.realmHosts" $top | fromYaml).hosts | default list -}}{{- if eq (toString $h.realm) $up -}}{{- $own = true -}}{{- end -}}{{- end -}}
{{- if and $up (ne $up $platform) (not $own) -}}{{- $realms = append $realms $up -}}{{- end -}}
{{- end -}}
{{- $paths := list -}}
{{- range $r := $realms -}}
{{- range $p := (include "inst.keycloakRealmPrefixes" (list $top $r) | fromYaml).paths -}}
{{- if not (has $p $paths) -}}{{- $paths = append $paths $p -}}{{- end -}}
{{- end -}}
{{- end -}}
{{- dict "realms" $realms "paths" $paths | toYaml -}}
{{- end -}}

{{/* inst.realmHosts — the validated exposure.additionalRealmHosts set. args: $top. Returns YAML
     `hosts:` list of {host, realm, listener, paths}. Renders NOTHING (empty list) when the list is
     empty/absent or features.keycloak is off -- the accessRequestIntake posture, NOT keycloakRealm's
     `fail`: an install without a customer IdP is legitimate, and the feature gate is checked FIRST so
     a disabled Keycloak can never fail the render. Four guards, all `fail` (a config that disagrees
     with itself about which host serves what is a bug; choosing quietly is how the wrong thing
     becomes public). edge.yaml (listener + SAN) and httproutes.yaml (route) both call this, so the
     listener set and the route set cannot drift. */}}
{{- define "inst.realmHosts" -}}
{{- $top := . -}}
{{- $out := list -}}
{{- $in := (default dict $top.Values.exposure).additionalRealmHosts | default list -}}
{{- if and $in (eq (include "inst.featureEnabled" (list $top "keycloak")) "true") -}}
{{- $platform := include "inst.platformRealm" $top -}}
{{- $seenHost := dict -}}{{- $seenRealm := dict -}}
{{- range $e := $in -}}
{{- $h := lower (toString $e.host) -}}
{{- if hasKey $seenHost $h -}}{{- fail (printf "exposure.additionalRealmHosts: host %q appears more than once. Each entry publishes one realm on its own host; a repeated host would route two realms (or one realm twice) on the same origin." $e.host) -}}{{- end -}}
{{- if hasKey $seenRealm $e.realm -}}{{- fail (printf "exposure.additionalRealmHosts: realm %q appears more than once. Two hosts for one realm would publish it on two origins, splitting cookie scope and issuer." $e.realm) -}}{{- end -}}
{{- if eq $e.realm $platform -}}{{- fail (printf "exposure.additionalRealmHosts: realm %q is the platform realm (componentValues.krateo-keycloak-realm.realm.name) the portal signs into. A second origin for it splits cookie scope and produces sign-in failures that look like anything but a routing bug; the platform realm is served on the Keycloak host." $e.realm) -}}{{- end -}}
{{- if eq $e.realm "master" -}}{{- fail "exposure.additionalRealmHosts: realm \"master\" is the Keycloak admin realm. Publishing it would put the admin sign-in and token endpoints on a public host, which is exactly what this route exists to prevent. Name the customer IdP realm instead." -}}{{- end -}}
{{- $_ := set $seenHost $h true -}}{{- $_ := set $seenRealm $e.realm true -}}
{{- $out = append $out (dict "host" $e.host "realm" $e.realm "listener" (printf "https-realm-%s" (replace "." "-" $h)) "paths" (include "inst.keycloakRealmPrefixes" (list $top $e.realm) | fromYaml).paths) -}}
{{- end -}}
{{- end -}}
{{- dict "hosts" $out | toYaml -}}
{{- end -}}

{{/* inst.signInClosed -- "true" while exposure.signInMaintenance is on: the public routes of authn and Keycloak refuse
     every request. Read by httproutes.yaml (host mode) and inst.platformRoutes (path mode). Hostnames, listeners and
     certificate names are NOT derived from it: opening again must not issue a certificate or wait for DNS. arg: root. */}}
{{- define "inst.signInClosed" -}}
{{- if eq (toString (dig "signInMaintenance" false (default dict .Values.exposure))) "true" -}}true{{- end -}}
{{- end -}}

{{/*
inst.platformRoutes — the portal stack's path-mode routing, one entry per component with a
`gatewayPath`, for agentgateway-policies' spec.platformRoutes.

Args: (list $top $components $gwPlatformPort $gwTLS $gwCertRef)
Returns: `routes: <yaml list>`, so the caller does (include ... | fromYaml).routes.

EXTRACTED FROM compositions.yaml 2026-11-14, for the same reason inst.subAgents was: that file
LISTs every CRD with `lookup` at its head, `helm template` DISABLES lookup, so it renders ZERO
composition objects and nothing inline in it can be exercised by any render. As a named helper it
is reachable from a probe chart with synthetic components and no cluster.

WHY NOW. Diego approved moving authn's path-mode prefix from /auth to /authn, because /auth in path
mode routes to authn (PathPrefix, rewrite on) and SWALLOWS the frontend's OIDC callback — the SPA
route /auth?kind=oidc, which authn answers with a 404 and the authorization code is lost. The claim
that moving the prefix fixes it rested on READING this code, and he approved it on condition the
render is PROVEN first. frontend asked for the sharper assertion: that /auth EXACT, WITH A QUERY,
is matched by NO authn route afterwards — not merely that /authn exists, which would pass while
leaving the bug.

The $gwPathMode gate stays at the CALL SITE. This helper answers "what routes do these components
imply"; whether path mode is on is the caller's question, and keeping it out means the helper can
be tested without faking that flag.
*/}}
{{- define "inst.platformRoutes" -}}
{{- $top := index . 0 -}}
{{- $components := index . 1 -}}
{{- $gwPlatformPort := index . 2 -}}
{{- $gwTLS := index . 3 -}}
{{- $gwCertRef := index . 4 -}}
{{- $routes := list }}
{{- range $d := $components }}
{{/* ENABLEMENT IS CHECKED FIRST, before any path computation, and that ordering is load-bearing.
     My first version computed the paths at the top of this loop, so the keycloakRealm derivation
     -- and its `fail` when relativePath is unset -- ran for EVERY pin carrying
     gatewayPathsFrom, enabled or not. On a cluster with features.keycloak false that would have
     failed the whole umbrella render over a component it does not install. It passed my first
     test only because a disabled component happens to be absent from $components, which is luck
     rather than design: this loop must not depend on that. Gating here makes a disabled
     component cost nothing and cannot fail. */}}
{{- if and (eq (include "inst.compEnabled" (list $top $d)) "true") (ne (toString $d.expose) "false") }}
{{/* PATHS: one route per prefix. `gatewayPath` (string) stays the single-prefix form and renders
     BYTE-IDENTICALLY to before -- the four portal pins (authn /authn, snowplow /content, frontend /,
     krateo-sse-proxy /events) are untouched by this change, which is the control the PR asserts.
     `gatewayPaths` (list) is the multi-prefix form. Setting BOTH is a render failure rather than a
     silent precedence rule: a pin that disagrees with itself about its own routes is a bug, and
     picking one quietly is how the WRONG prefix ends up public.

     `gatewayPathsFrom` names a DERIVATION instead of literal paths. Keycloak needs one because its
     prefixes are built from two values that can both change:
       componentValues.keycloak.keycloak.http.relativePath          e.g. /keycloak
       componentValues.krateo-keycloak-realm.realm.name             default krateo
     Hard-coding /keycloak/realms/krateo/ in the pin would repeat exactly the coupling this PR also
     fixes for baseUrl/tokenEndpoint: rename the realm or move the relative path and the route
     silently stops matching, with every composition Ready. Deriving all three from the same two
     values makes them agree by CONSTRUCTION.

     Why a NAMED derivation and not a name match on `keycloak`: the pin declares which rule applies,
     so the coupling is greppable from the pins file and adding a second rule is an explicit act.
     keycloak-provider-kog measured the hazard this shape avoids: `/keycloak/realms/` alone would
     also expose the MASTER realm's sign-in and token endpoints to the internet, so admin passwords
     could be tried there even with /keycloak/admin unrouted. Only the one realm is exposed. */}}
{{- $paths := list }}
{{- if and $d.gatewayPath $d.gatewayPaths }}
{{- fail (printf "components[%s]: sets BOTH gatewayPath (%s) and gatewayPaths (%v). Use one: gatewayPath for a single prefix, gatewayPaths for several. Choosing between them silently would decide which prefix becomes PUBLIC." $d.name $d.gatewayPath $d.gatewayPaths) }}
{{- end }}
{{- if and $d.gatewayPathsFrom (or $d.gatewayPath $d.gatewayPaths) }}
{{- fail (printf "components[%s]: sets gatewayPathsFrom (%s) together with literal paths. A derived component must not also carry literals -- the literals would be dead and the derivation would look unused." $d.name $d.gatewayPathsFrom) }}
{{- end }}
{{- if $d.gatewayPaths }}
{{- $paths = $d.gatewayPaths }}
{{- else if $d.gatewayPath }}
{{- $paths = list $d.gatewayPath }}
{{- else if $d.gatewayPathsFrom }}
{{- if eq $d.gatewayPathsFrom "keycloakRealm" }}
{{/* The prefix rule itself lives in inst.keycloakRealmPrefixes (one realm, two prefixes, no /admin,
     trailing slashes, relativePath normalised), shared with exposure.additionalRealmHosts so the
     two call sites cannot drift. THIS call site keeps its own guard: in PATH mode an empty
     relativePath is a misconfiguration (Keycloak would share the root with the SPA), whereas on a
     host-mode additionalRealmHosts host an empty relativePath is the normal case. */}}
{{- $rp := (include "inst.keycloakRealmPrefixes" (list $top (include "inst.platformRealm" $top)) | fromYaml).relativePath }}
{{- if not $rp }}
{{- fail (printf "components[%s]: gatewayPathsFrom=keycloakRealm needs componentValues.keycloak.keycloak.http.relativePath, which is empty. On a gatewayMode=path cluster Keycloak MUST be served under a path prefix -- exposure.hosts is host-mode only, so it cannot be given a subdomain, and the issuer in its tokens must stay stable whatever path a request arrives on. Set it to e.g. /keycloak (no trailing slash). Without it there is no prefix to route and every OIDC login would 200 with the SPA instead." $d.name) }}
{{- end }}
{{- $paths = (include "inst.keycloakRealmPrefixes" (list $top (include "inst.platformRealm" $top)) | fromYaml).paths }}
{{- else if eq $d.gatewayPathsFrom "accessRequestIntake" }}
{{/* IDENTITY-LIFECYCLE'S ACCESS-REQUEST INTAKE, and it is the OPPOSITE failure posture to
     keycloakRealm above. keycloakRealm FAILS when its input is missing, because a Keycloak that is
     enabled and unrouted is broken. This one must render NOTHING, silently, when the feature is
     off: an identity-lifecycle install without access requests is a legitimate configuration, and
     `if $paths` below already turns an empty list into no rule and no backend.

     Copying keycloakRealm's `fail` here would break every IL install that does not want the
     feature. Same mechanism, inverted posture -- which is exactly what gets copied wrong.

     WHY THE INTAKE NEEDS A ROUTE AT ALL (keycloak-provider-kog, measured on kc-roll057 and
     confirmed on krateo-057): IL's own intake.route renders only for a HOST-mode gateway -- "where
     the installer routes by path, it renders nothing". So on a path-mode cluster the intake
     Deployment runs and NOTHING routes to it: 057 had 26 HTTPRoutes, 27 rules, zero mentioning
     request-access. A browser's POST /request-access/api/... matched platform-frontend `/` and
     reached the SPA.

     ONE PREFIX COVERS THE WHOLE PUBLIC SURFACE. From internal/intake/server.go at IL 0.4.4 the
     intake serves exactly /request-access/api/v1/{requests,username-checks,confirmations,hubspot}.
     /healthz is probes-only and falls outside the prefix anyway. NO REWRITE: the intake serves
     under the prefix itself.

     NOT /request-access/confirm -- that page is NOT the intake's and not the frontend's either. It
     is portal's public-pages chart at /public/request-access-confirm, which is a separate pinned
     component. */}}
{{- $cv := default dict $top.Values.componentValues }}
{{- if eq (toString (dig "identity-lifecycle" "accessRequest" "intake" "enabled" false $cv)) "true" }}
{{- $paths = list "/request-access/api" }}
{{- end }}
{{- else }}
{{- fail (printf "components[%s]: gatewayPathsFrom=%s is not a derivation this chart knows. The ones this chart knows are keycloakRealm and accessRequestIntake." $d.name $d.gatewayPathsFrom) }}
{{- end }}
{{- end }}
{{- if $paths }}
{{- $backendName := include "inst.svcname" (list $top $d.svcMatch) }}
{{/* A DERIVED ROUTE FALLS BACK TO ITS svcMatch, NOT ITS COMPONENT NAME (keycloak-provider-kog).
     The generic fallback is $d.name, which for identity-lifecycle is the Service
     `identity-lifecycle` -- a name IL never renders. Mid-install, or wherever the lookup is
     vacuous, that produces a route pointing at a Service that will never exist: a dangling
     backend that looks configured. For a derived route the exact svcMatch is always the right
     target, so the route can only ever point at identity-lifecycle-intake. Whether this should
     become the GENERAL fallback belongs with the svcMatch exact-only work, not here. */}}
{{- if not $backendName }}
{{- if and $d.gatewayPathsFrom $d.svcMatch }}{{- $backendName = $d.svcMatch }}
{{- else }}{{- $backendName = $d.name }}{{- end }}
{{- end }}
{{/* THE CONTAINS-FALLBACK IS A REAL HAZARD FOR A DERIVED PUBLIC ROUTE, and it is already
     load-bearing elsewhere so it cannot simply be removed. inst.svcname is `$exact | default
     $contains`: an exact Service name wins, but when none exists it returns the FIRST Service whose
     name CONTAINS the svcMatch string.

     Measured on krateo-057: krateo-sse-proxy resolves THROUGH that fallback today (svcMatch
     `sse-proxy`, no such Service, resolves to `krateo-sse-proxy`), and five more are safe only
     because an exact Service happens to exist -- authn's `authn` also matches `authn-internal`,
     the TLS-only listener on 8090.

     For THIS route the sibling is `identity-lifecycle-intake-metrics` on port 9090
     (keycloak-provider-kog). A fallback onto it would publish a metrics port on a PUBLIC path and
     come up healthy, because the route would exist and the backend would answer. So a derived
     route refuses the fallback: exact or fail. The general fix to inst.svcname is a separate
     change in two releases. */}}
{{/* THE GUARD MUST NOT FIRE ON A VACUOUS LOOKUP. `lookup` returns nothing under `helm template`
     and `--dry-run=client`, so inst.svcname comes back EMPTY and line above falls back to
     $d.name -- which is not the svcMatch and would trip a naive `ne`. My first version did exactly
     that and broke all three tests plus every non-cluster render. So: fire only when the lookup
     RESOLVED something and that something is not the exact name. Empty means "no cluster to ask",
     which is not evidence of a wrong backend. */}}
{{- $resolved := include "inst.svcname" (list $top $d.svcMatch) }}
{{- if and $d.gatewayPathsFrom $resolved (ne $resolved $d.svcMatch) }}
{{- fail (printf "components[%s]: gatewayPathsFrom=%s resolved its backend to Service %q, which is NOT the exact svcMatch %q. inst.svcname fell back to a CONTAINS match. For a derived PUBLIC route that is refused: the sibling may be a metrics or internal listener (identity-lifecycle-intake-metrics:9090 is exactly this case), and the route would come up healthy on the wrong port. Create the exact Service, or correct svcMatch." $d.name $d.gatewayPathsFrom $resolved $d.svcMatch) }}
{{- end }}
{{/* Listener + ports: default to the shared platform-http:$gwPlatformPort listener and the peer's
     exposePort backend — the four portal pins (authn/snowplow/frontend/sse-proxy) carry NO
     gatewayListener/gatewayPort so these fallbacks reproduce today's route byte-identically. A
     component that needs its OWN listener (HyperDX: platform-hdx:3000, a Next.js root-asset app that
     can't be path-prefixed) sets gatewayListener + gatewayPort, and gatewayPort also becomes its
     backend port (it has no exposePort pin). */}}
{{/* Listener spec — normally the shared platform-http:$gwPlatformPort (or the component's own, e.g.
     HyperDX's platform-hdx:3000). Under path-mode TLS the DEFAULT (platform-http) routes move to the
     platform-https:443 HTTPS listener (protocol + Terminate tls → exposure.tls.certificateRef), so the
     whole single-origin portal is served over TLS.

     EVERY platform listener follows, not just the shared one. They all land on the platform Gateway,
     which the agentgateway controller gives ONE LoadBalancer Service — so they share a single public
     IP. Leaving a component with its OWN listener on plaintext while the portal moved to :443 served
     that component in the clear on the same public address as the HTTPS portal, and every template
     still rendered correctly because each listener was individually valid. That is how HyperDX ended
     up reachable over public HTTP on :3000: a Next.js root-asset app can't be path-prefixed, so it
     gets its own listener, and only the shared listener was being upgraded. A component listener
     keeps its own NAME and PORT and gains the same protocol + certificateRef — the certificate is
     for exposure.tls.host, which is valid on any port. agentgateway-policies now refuses a mixed
     posture outright, so this and that guard have to agree.

     Off (no exposure.tls) => byte-identical: every listener stays plaintext, the documented HTTP
     mode. */}}
{{- $lname := default "platform-http" $d.gatewayListener }}
{{- $lspec := dict "name" $lname "port" (int (default $gwPlatformPort $d.gatewayPort)) }}
{{- if $gwTLS }}
{{- if eq $lname "platform-http" }}
{{- $lspec = dict "name" "platform-https" "port" 443 "protocol" "HTTPS" "tls" (dict "certificateRef" $gwCertRef) }}
{{- else }}
{{- $lspec = dict "name" $lname "port" (int (default $gwPlatformPort $d.gatewayPort)) "protocol" "HTTPS" "tls" (dict "certificateRef" $gwCertRef) }}
{{- end }}
{{- end }}
{{/* exposure.signInMaintenance: the prefix STAYS and its backend is a Service that does not exist, so the gateway answers
     with an error. Dropping the entry would let the prefix fall through to the portal's `/`. */}}
{{- if and (has $d.name (list "authn" "keycloak")) (eq (include "inst.signInClosed" $top) "true") }}
{{- $backendName = "sign-in-maintenance" }}
{{- end }}
{{- range $i, $p := $paths }}
{{/* NAME: a single-prefix component keeps its BARE name, so the existing four routes are
     byte-identical. Several prefixes get <name>-<index>, because two HTTPRoutes sharing a name
     would collide and agentgateway-policies requires them unique. */}}
{{- $rname := $d.name }}
{{- if gt (len $paths) 1 }}{{- $rname = printf "%s-%d" $d.name $i }}{{- end }}
{{- $route := dict
     "name" $rname
     "listener" $lspec
     "pathPrefix" $p
     "rewrite" (default false $d.gatewayRewrite)
     "backend" (dict "name" $backendName "port" (int (default $d.exposePort $d.gatewayPort)))
     "auth" (dict "mode" (default "public" $d.gatewayAuth)) }}
{{- $routes = append $routes $route }}
{{- end }}
{{- end }}
{{- end }}
{{- end }}
routes:
{{- if gt (len $routes) 0 }}
{{ toYaml $routes | indent 2 }}
{{- else }} []
{{- end }}
{{- end -}}
{{/* inst.servedVersion -- the version the Installer's own compositions are SERVED at: v0-3-<release>.
     It is the chart version with dots turned to dashes, which is how core-provider names the served
     version of a CompositionDefinition's chart, and it changes with EVERY roll. ONE definition for the
     bootstrap hooks, so they cannot drift from each other.
     arg: (the root context). */}}
{{- define "inst.servedVersion" -}}
{{- printf "v%s" (.Chart.Version | toString | replace "." "-") -}}
{{- end -}}

{{/* ---------------------------------------------------------------------------------------
     inst.componentInstances — the EXTRA named instances of a component, validated.
     args: (list $top $components [strict])   strict (only self-bootstrap.yaml passes it) refuses a duplicate name instead of skipping it
     returns JSON {"rows": [ {component, instance, name, values}, ... ],
                   "skipped": { <component>: [ <reason>, ... ] },
                   "declared": { <component>: <n> } }

     WHAT AN EXTRA INSTANCE IS. A second (third, ...) composition CR of an already-pinned component, with
     its own Helm release and its own values, under that component's single CompositionDefinition. The
     primary instance (componentValues.<component>) is untouched. The CR and its release are named
     `<component>-<instance>`. Design: docs/design/component-instances.md.

     WHY IT IS ONE HELPER, READ BY THREE FILES. compositions.yaml emits the rows, withheld-components.yaml
     reports on them and self-bootstrap.yaml calls it so a bad instance refuses the install. A reporter that
     re-derived the rows would be a second copy of the validation.

     TWO KINDS OF REFUSAL, and the line between them is whether the CR can carry the state in.
     The upgrade patch writes the Installer CR BEFORE the umbrella renders, and the CR's spec arrives here as
     .Values on every later render (chart-inspector's included). A `fail` on state the CR can hold therefore
     freezes the cluster and `helm rollback` cannot clear it (the class documented at the top of
     inst.componentsYaml). So:
       SKIPPED, never failed, and reported by krateo-withheld-components: an unknown component, a component
         that is not (or no longer) opted in, a registerOnly component, a name that collides with another
         component or another instance, and a DUPLICATE name (the first entry wins). Each can arrive in the CR:
         the first four appear AFTER it was written, by a later pin or override, and a duplicate is not rejected
         by the apiserver because list-type=map is a server-side-apply merge hint and not validation (measured
         on a live apiserver, PR #1239 / 0.3.726).
       FAILED: an invalid DNS-1123 name and a name over the Helm release-name limit. pattern and maxLength ARE
         enforced on CR writes (measured on the served CRD), so a CR cannot hold them; they can only come from a
         values file, where refusing is the point. A duplicate in a values file is refused early too, in STRICT
         mode from self-bootstrap.yaml, which renders from the operator's values and never from the CR.

     NO `lookup`, so it is a pure function of the values and the pin list and renders under `helm template`.
     --------------------------------------------------------------------------------------- */}}
{{- define "inst.componentInstances" -}}
{{- $top := index . 0 -}}{{- $comps := index . 1 -}}{{- $strict := and (gt (len .) 2) (index . 2) -}}
{{- $in := default dict $top.Values.componentInstances -}}
{{- $byName := dict -}}
{{- range $c := $comps -}}{{- $_ := set $byName (toString $c.name) $c -}}{{- end -}}
{{- $rows := list -}}
{{- $skipped := dict -}}
{{- $declared := dict -}}
{{- $taken := dict -}}
{{- range $cname, $list := $in -}}
{{- $_ := set $declared $cname (len (default list $list)) -}}
{{- $c := get $byName $cname -}}
{{- $why := "" -}}
{{- if not $c -}}{{- $why = "unknown component" -}}
{{- else if not $c.multiInstance -}}{{- $why = "the component's pin does not declare multiInstance: true (not opted in)" -}}
{{- else if $c.registerOnly -}}{{- $why = "the component is registerOnly, so it is registered but never emitted" -}}
{{- end -}}
{{- if $why -}}
{{- $_ := set $skipped $cname (append (default list (get $skipped $cname)) $why) -}}
{{- else -}}
{{- $mine := dict -}}
{{- range $i, $inst := $list -}}
{{- $iname := toString (default "" $inst.name) -}}
{{- if not (regexMatch "^[a-z0-9]([-a-z0-9]*[a-z0-9])?$" $iname) -}}
{{- fail (printf "componentInstances.%s[%d].name %q is not a DNS-1123 label (lowercase alphanumerics and '-', starting and ending alphanumeric)." $cname $i $iname) -}}
{{- end -}}
{{- $full := printf "%s-%s" $cname $iname -}}
{{- if gt (len $full) 53 -}}
{{- fail (printf "componentInstances.%s[%d].name %q: the Helm release name %q would be %d characters, over Helm's limit of 53. Use a name of at most %d characters." $cname $i $iname $full (len $full) (sub 52 (len $cname))) -}}
{{- end -}}
{{- if hasKey $mine $iname -}}
{{- /* A DUPLICATE can arrive through the CR: list-type=map is a server-side-apply merge hint, not validation (measured on a live apiserver,
       PR #1239 / 0.3.726: a duplicate was ACCEPTED by both an RFC-7386 merge patch, the self-bootstrap's write path, and a full replace).
       So it is never a render failure here. The FIRST entry with a name wins and later duplicates are skipped and reported. A values file
       is refused earlier, by self-bootstrap.yaml (STRICT), which renders from the operator's values and never from the CR. */ -}}
{{- if $strict -}}
{{- fail (printf "componentInstances.%s: duplicate instance name %q. Names are unique within a component." $cname $iname) -}}
{{- end -}}
{{- $_ := set $skipped $cname (append (default list (get $skipped $cname)) (printf "duplicate instance name %q" $iname)) -}}
{{- else -}}
{{- $_ := set $mine $iname true -}}
{{- if hasKey $byName $full -}}
{{- $_ := set $skipped $cname (append (default list (get $skipped $cname)) (printf "%q is already the name of a component" $full)) -}}
{{- else if hasKey $taken $full -}}
{{- $_ := set $skipped $cname (append (default list (get $skipped $cname)) (printf "%q is already produced by another instance (%s)" $full (get $taken $full))) -}}
{{- else -}}
{{- $_ := set $taken $full (printf "%s/%s" $cname $iname) -}}
{{- $rows = append $rows (dict "component" $cname "instance" $iname "name" $full "values" (default dict $inst.values)) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- dict "rows" $rows "skipped" $skipped "declared" $declared | toJson -}}
{{- end -}}

{{/* inst.versionAtLeast -- "true" when `version` is a plain X.Y.Z (an optional leading v) at or above `floor`, compared as numbers;
     "" otherwise, also for a version that is missing or cannot be read, never an error. args: (list version floor). */}}
{{- define "inst.versionAtLeast" -}}
{{- $v := toString (index . 0) -}}
{{- if regexMatch "^v?[0-9]+\\.[0-9]+\\.[0-9]+$" $v -}}
{{- if semverCompare (printf ">=%s" (index . 1)) $v -}}true{{- end -}}
{{- end -}}
{{- end -}}

{{/* inst.nightlyReviewClickhouse (list $top $components) -> JSON {url, reason}. The ClickHouse HTTP address nightly-review reads
     its logs from, DERIVED from the krateo-observability this platform installs: <clickstack.fullnameOverride>-clickhouse-clickhouse-
     headless in that component's namespace, port 8123. The chart's default is empty, and with it no log is read while the run still
     ends as PartiallyCompleted. An address whose login does not work is worse (two sources missing and a refused login every night),
     so it is filled only when the login the chart names by default is there too: nightly-review 0.2.16 or later, in the namespace of
     krateo-observability (only there is its Secret created), with ClickHouse on, and no login of another name set. The address is
     the plain HTTP port: componentValues has no key today that closes it; a change that adds one decides here too.
     url: what to fill, "" for nothing. reason: said in krateo-withheld-report when nightly-review is on and nothing is filled.
     A config.clickhouseUrl set in componentValues, "" included, is the platform's own answer: nothing is derived, nothing is said. */}}
{{- define "inst.nightlyReviewClickhouse" -}}
{{- $top := index . 0 -}}{{- $components := index . 1 -}}
{{- $nr := dict -}}{{- $obs := dict -}}
{{- range $m := $components -}}
{{- if and (not $m.registerOnly) (eq (include "inst.compEnabled" (list $top $m)) "true") -}}
{{- if eq $m.name "nightly-review" -}}{{- $nr = $m -}}{{- end -}}
{{- if eq $m.name "krateo-observability" -}}{{- $obs = $m -}}{{- end -}}
{{- end -}}
{{- end -}}
{{- $out := dict "url" "" "reason" "" -}}
{{- $cv := default dict $top.Values.componentValues -}}
{{- /* One level at a time: a level written as null must read as "nothing written", and dig stops the render there. */ -}}
{{- $nrv := default dict (get $cv "nightly-review") -}}
{{- if and $nr (not (hasKey (default dict (get $nrv "config")) "clickhouseUrl")) (include "inst.versionAtLeast" (list $nr.version "0.2.16")) -}}
{{- $stack := default dict (get (default dict (get $cv "krateo-observability")) "clickstack") -}}
{{- $name := default "krateo-clickstack" (get $stack "fullnameOverride") -}}
{{- $ch := default dict (get $stack "clickhouse") -}}
{{- $chOn := "true" -}}{{- if hasKey $ch "enabled" -}}{{- $chOn = toString (get $ch "enabled") -}}{{- end -}}
{{- $sec := default dict (get (default dict (get $nrv "secrets")) "clickhouse") -}}
{{- $login := "clickhouse-nightly-reader-credentials" -}}{{- if hasKey $sec "name" -}}{{- $login = toString (get $sec "name") -}}{{- end -}}
{{- $why := "" -}}
{{- if not $obs -}}{{- $why = "krateo-observability is not installed here" -}}
{{- else if eq $chOn "false" -}}{{- $why = "the ClickHouse of krateo-observability is switched off" -}}
{{- else if ne (include "inst.compNamespace" (list $top $nr.namespace)) (include "inst.compNamespace" (list $top $obs.namespace)) -}}{{- $why = "it runs in another namespace than krateo-observability, so the Secret of its ClickHouse login is not there" -}}
{{- else if ne $login "clickhouse-nightly-reader-credentials" -}}{{- $why = "componentValues.nightly-review.secrets.clickhouse.name names another login than the one krateo-observability creates" -}}
{{- end -}}
{{- if $why -}}
{{- $_ := set $out "reason" (printf "nightly-review reads no logs unless componentValues.nightly-review.config.clickhouseUrl is set: %s" $why) -}}
{{- else -}}
{{- $_ := set $out "url" (printf "http://%s-clickhouse-clickhouse-headless.%s.svc:8123" $name (include "inst.compNamespace" (list $top $obs.namespace))) -}}
{{- end -}}
{{- end -}}
{{- $out | toJson -}}
{{- end -}}

{{/* inst.assistantsFloors -- with namespaces.assistants, the first version of each component that can have the assistants in a
     namespace of their own. An older one, switched on, is refused (assistants-namespace-guard.yaml). A new tool server or assistant
     is one line. Accepting the key is not enough for an assistant: an older one renders green and leaves its prompts behind.
     model-configs has no line: every version will do. */}}
{{- define "inst.assistantsFloors" -}}
kagent: "0.1.40"
agentgateway-controller: "0.8.44"
agentgateway-policies: "0.8.44"
repo-mcp-server: "0.2.0"
structure-graph-mcp-server: "0.2.0"
clickhouse-mcp-server: "0.1.19"
config-refs-mcp-server: "0.4.0"
agentiko-portal-mcp-server: "0.4.0"
web-search-mcp-server: "0.2.0"
agentiko: "0.9.0"
installer-agent: "0.4.2"
incident-agent: "0.3.18"
authn-agent: "0.24.8"
snowplow-agent: "1.2.10"
frontend-agent: "1.5.15"
clickstack-agent: "3.2.2"
core-provider-agent: "0.67.0"
nightly-review: "0.2.16"
frontend: "1.8.249"
builder-gate: "1.8.249"
{{- end -}}

{{/* inst.agentGatewayPort -- the agent gateway's port, which the fronts beside the assistants listen on too. */}}
{{- define "inst.agentGatewayPort" -}}
{{- int (default 8080 (dig "agentgateway-policies" "gateway" "port" 8080 (default dict .Values.componentValues))) -}}
{{- end -}}

{{/* inst.compositionLive -- the composition inst.compositionExistsAny finds, itself, as JSON ("{}" if there is none). Read at any
     served version: right after a version change the running one is still the old version's, and the new one may not be served
     yet. args: (list $top "Kind" "name" $allCRDs <namespace or nil>) */}}
{{- define "inst.compositionLive" -}}
{{- $top := index . 0 -}}{{- $kind := index . 1 -}}{{- $name := index . 2 -}}{{- $allCRDs := index . 3 -}}
{{- $ns := include "inst.compositionNamespace" (list $top $name (index . 4)) -}}
{{- $live := dict -}}
{{- range $t := splitList " " (include "inst.servedTags" (list $kind $allCRDs)) -}}
{{- if and (not $live) $t -}}{{- if (eq (include "inst.namespaceThere" (list $top $ns)) "true") -}}{{- $live = default dict (lookup (printf "composition.krateo.io/%s" $t) $kind $ns $name) -}}{{- end -}}{{- end -}}
{{- end -}}
{{- $live | toJson -}}
{{- end -}}

{{/* inst.toolServerRefs -- which tool server (or other assistant) each assistant names, and what the installer does when it is
     not installed: <assistant>: {<server's component>: <the value of the assistant's chart that switches the reference off>},
     or `withhold` where its chart has no such value: then the assistant is not installed without the server.
     An assistant of one feature can name a server of another: incident-agent comes with coreAgents, the ClickHouse server with
     specialistAgents. builder-gate-portal-builder is the builder gate's instance portal-builder: there is one only while
     builder-gate is installed and lists it. agentiko's web search is not here: it has a feature of its own. */}}
{{- define "inst.toolServerRefs" -}}
agentiko:
  repo-mcp-server: mcpServers.repoSearch.enabled
  structure-graph-mcp-server: mcpServers.structureGraph.enabled
  config-refs-mcp-server: mcpServers.configRefs.enabled
  agentiko-portal-mcp-server: prompts.portalProtocol
installer-agent:
  repo-mcp-server: repoSearch.enabled
core-provider-agent:
  repo-mcp-server: repoSearch.enabled
  structure-graph-mcp-server: structureGraph.enabled
incident-agent:
  repo-mcp-server: repoSearch.enabled
  clickhouse-mcp-server: telemetry.enabled
  config-refs-mcp-server: k8sAnalyze.enabled
authn-agent:
  repo-mcp-server: repoSearch.enabled
snowplow-agent:
  repo-mcp-server: repoSearch.enabled
  config-refs-mcp-server: validateManifest.enabled
frontend-agent:
  repo-mcp-server: repoSearch.enabled
  config-refs-mcp-server: validateManifest.enabled
  builder-gate-portal-builder: builderGate.enabled
  snowplow-agent: snowplowAgent.enabled
clickstack-agent:
  repo-mcp-server: repoSearch.enabled
  clickhouse-mcp-server: withhold
{{- end -}}

{{/* inst.installed -- the names of what this platform installs, as JSON {name: true}. registerOnly and a feature that is off both
     mean not installed. A component held back for now (a dependency not Ready, an API group not yet served) counts as installed,
     so a reference can name a server that has not arrived yet: the first minutes of an installation look the same, and telling
     them apart would flip the value. args: (list $top) */}}
{{- define "inst.installed" -}}
{{- $top := index . 0 -}}
{{- $installed := dict -}}
{{- range $m := (include "inst.componentsYaml" $top | fromYaml).components -}}
{{- if and (not $m.registerOnly) (eq (include "inst.compEnabled" (list $top $m)) "true") -}}
{{- $_ := set $installed $m.name true -}}
{{- if eq $m.name "builder-gate" -}}
{{- range $i := default list (dig "builder-gate" "instances" list (default dict $top.Values.componentValues)) -}}
{{- if and (kindIs "map" $i) (eq (toString $i.name) "portal-builder") -}}{{- $_ := set $installed "builder-gate-portal-builder" true -}}{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- $installed | toJson -}}
{{- end -}}

{{/* inst.missingServer -- the server this assistant cannot work without and that is not installed, or "". args: (list $top "<assistant>") */}}
{{- define "inst.missingServer" -}}
{{- $top := index . 0 -}}{{- $name := index . 1 -}}
{{- range $server, $path := default dict (get (include "inst.toolServerRefs" $top | fromYaml) $name) -}}
{{- if and (eq $path "withhold") (not (hasKey (include "inst.installed" (list $top) | fromJson) $server)) -}}{{- $server -}}{{- end -}}
{{- end -}}
{{- end -}}

{{/* inst.keptWithoutServer -- the note for an assistant that is already there and whose server (`withhold`) is not installed, or "".
     args: (list $top <component> $allCRDs) */}}
{{- define "inst.keptWithoutServer" -}}
{{- $top := index . 0 -}}{{- $c := index . 1 -}}{{- $allCRDs := index . 2 -}}
{{- $missing := include "inst.missingServer" (list $top $c.name) -}}
{{- if and $missing (eq (include "inst.compositionExistsAny" (list $top $c.kind $c.name $allCRDs $c.namespace)) "true") -}}
{{- printf "kept: %s is already installed, and it cannot work without %s, which is not installed here. Install that server, or set registerOnly: true on the %s entry in components and delete its composition" $c.name $missing $c.name -}}
{{- end -}}
{{- end -}}

{{/* inst.modelConfigsWithoutVertex -- "true" for the model owner from model-configs 0.2.0 on: that chart has no Vertex path of its own any
     more and refuses vertexAI.enabled=true. arg: the component. */}}
{{- define "inst.modelConfigsWithoutVertex" -}}
{{- if and .modelOwner (eq (include "inst.versionAtLeast" (list .version "0.2.0")) "true") -}}true{{- end -}}
{{- end -}}

{{/* inst.modelRoute -- do the fleet's models go through the agent gateway? arg: the root context. JSON {on: bool, local: bool}.
     The SAME switch as in the model-configs chart (0.1.6 to 0.5.0): agentgateway.modelRoute.enabled when it is set, else
     agentgateway.enabled and not localModel. What the installer itself writes there is included: features.agentGateway sets
     agentgateway.enabled, and an llm.enabled false of agentgateway-policies takes the route away. A componentValues value wins.
     local: the models are the local one, so vertexAI is never read. */}}
{{- define "inst.modelRoute" -}}
{{- $cv := default dict .Values.componentValues -}}
{{- $mc := default dict (index $cv "model-configs") -}}
{{- $gw := eq (toString .Values.features.agentGateway) "true" -}}
{{- $own := (include "inst.digSafe" (dict "from" $mc "path" (list "agentgateway" "enabled") "default" $gw) | fromJson).v -}}
{{- $lcv := (include "inst.digSafe" (dict "from" $mc "path" (list "localModel" "enabled") "default" false) | fromJson).v -}}
{{- $local := or (eq (toString (default dict .Values.localModel).enabled) "true") (eq (toString $lcv) "true") -}}
{{- $llm := (include "inst.digSafe" (dict "from" $cv "path" (list "agentgateway-policies" "llm" "enabled") "default" true) | fromJson).v -}}
{{- $mr := (include "inst.digSafe" (dict "from" $mc "path" (list "agentgateway" "modelRoute" "enabled") "default" "unset") | fromJson).v -}}
{{- $on := and (eq (toString $own) "true") (not $local) -}}
{{- if ne (toString $mr) "unset" -}}{{- $on = eq (toString $mr) "true" -}}
{{- else if and $gw (eq (toString $llm) "false") -}}{{- $on = false -}}
{{- end -}}
{{- dict "on" $on "local" $local | toJson -}}
{{- end -}}
