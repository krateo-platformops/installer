---
type: Runbook
title: Upgrade and rollback
description: How to upgrade a running Krateo platform to a new installer version, and how to roll back safely — with the one gotcha that makes `helm rollback` the wrong tool.
tags: [runbook, upgrade, rollback, installer]
timestamp: 2026-08-20T00:00:00Z
---

# Upgrade and rollback

The `Installer` **CR is the source of truth** for a running platform — component versions,
`componentValues`, `exposure`, and the runtime `features` the installer-agent toggles. The
chart is a delivery mechanism that stamps that CR. This asymmetry is the thing to keep in
mind: every procedure below is really about getting the live CR to the state you want, not
about the Helm release.

## Upgrade

```sh
helm upgrade installer \
  oci://ghcr.io/krateo-platformops/charts/installer \
  --version <new> \
  --namespace krateo-system \
  --set bootstrap.coreProvider.enabled=true \
  --set bootstrap.waitForSynced=true \
  -f <your-live-values.yaml>
```

What happens (validated live, 0.3.39 → 0.3.40):

1. A chart version **is** the served version of the `Installer` CRD (`0.3.40` →
   `composition.krateo.io/v0-3-40`), so an upgrade is a **GVK migration**. The chart
   re-registers the `installer` CompositionDefinition at the new version; core-provider
   regenerates the CRD to serve `v<new>` and prunes the old served version.
2. The `post-upgrade` self-bootstrap hook (one Job; `bootstrap.waitForSynced=true` adds a second one
   that only waits) registers the definition, waits for `v<new>` to actually
   be served (a raw discovery GET, cache-proof), then **surgically merge-patch** only the
   chart-managed keys — `components`, `componentValues`, `exposure` — onto the live CR. Your
   runtime edits (`spec.features` except keys in `valuesOwnedFeatures`, operator overrides) are preserved.
3. core-provider reconciles the patched CR; each changed component's Composition re-renders
   and its Helm release moves to the new pin.

> **`spec.features` is applied at INSTALL time only — an upgrade does not re-apply it — except for
> the keys listed in `valuesOwnedFeatures`.** By default (`valuesOwnedFeatures: []`) the step-2
> merge-patch **excludes `features`**, so editing an unlisted flag in your values file and running
> `helm upgrade` has **no effect**: the live `spec.features` (operator runtime state) wins and is
> preserved. To flip an unlisted feature on a running platform, **patch the CR** — the change
> survives future upgrades:
>
> ```sh
> kubectl patch installers.<crVer>.composition.krateo.io installer -n krateo-system \
>   --type merge -p '{"spec":{"features":{"<key>":true}}}'
> ```
>
> (`<crVer>` is the served version of the running chart, e.g. `v0-3-40`.)
>
> A key listed in `valuesOwnedFeatures` **is** carried in the step-2 patch with the value from
> `features.<key>` (`true` or `false`). It **overrides a runtime toggle**: the next upgrade
> re-asserts the values value. A feature whose values setting differs from the chart default and is
> not listed fails the render, naming the key — add it to `valuesOwnedFeatures`. See
> [`docs/configuration.md`](../configuration.md#features--the-gates-over-the-dag).

**Verified end-to-end:** upgrading 0.3.39 → 0.3.40 (whose only pin change is portal
`1.6.0 → 1.6.3`) moved the live CR's portal pin to `1.6.3`, regenerated the `portals` CRD to
serve `v1-6-3`, and the running `portal` Helm release became `portal-1.6.3` — while a runtime
annotation stamped on the CR survived. The dependency DAG holds a component back until its
deps are Ready, so an under-capacity upgrade degrades to *slow*, not *broken*.

### An upgrade that did not finish

If Helm stops waiting (`--timeout`, or Ctrl-C), the update still finishes on its own: the Job in the
cluster does not need the Helm client. Helm reports the upgrade as failed all the same. Wait until the
`Installer` is Ready, then run the same command again with `--timeout 30m`, so that Helm records it as
deployed.

While an update is unfinished, the `Installer` object carries the note `krateo.io/update-unfinished`. It
goes away when the update completes. To read it:

```sh
kubectl get installers.composition.krateo.io installer -n krateo-system \
  -o jsonpath='{.metadata.annotations.krateo\.io/update-unfinished}'
```

- **The API server refused the change.** The update stops at once. The note, and the last line of the Job's
  log, name the field and the kind of refusal, never a value. Correct the values and upgrade again.
- **The Job ran for 20 minutes**, its limit. Helm reports failed and the note stays: run the same command
  again. `kubectl logs` is empty then, because the Job's pod has been removed. The note says what to do, and

  ```sh
  kubectl describe job installer-self-instance -n krateo-system
  ```

  shows `DeadlineExceeded`. If your platform collects pod logs, look for the Job's lines there.
- **A first install has no `Installer` object yet**, so there is no note: read the Job's log.

### Preconditions

- **Kubernetes ≥ 1.36.** The chart uses `MutatingAdmissionPolicy`
  (`admissionregistration.k8s.io/v1`), which is not served on ≤1.35 — the install fails at
  manifest-build with `no matches for kind MutatingAdmissionPolicy`.
- **Size `--timeout` to a full bring-up.** With `bootstrap.waitForSynced=true` the release
  stays `pending` until the platform converges; 40m is a safe ceiling.
- **`waitForSynced` reports Synced, not Ready.** It returns `deployed` once the CR is
  `Synced`, which can be before every workload is `Ready` (a component may still be
  scheduling). That is the composition-status aggregation gap tracked in `core-provider#72`,
  not an installer bug — but do not read `deployed` as "every pod is up".
- **core-provider 2.13.159: pin it only on a cluster already running ≥ 2.13.157.** This is
  one hazard fenced from both sides (the backward half is under
  [Rollback caveats](#rollback-caveats)). After 2.13.159 runs, live objects carry **only**
  the new finalizer name: provider-runtime v1.28 swaps `finalizer.managedresource.krateo.io`
  for `managedresource.krateo.io/finalizer` on a live object's first pass, treats either
  name as present, and removes both on delete. A pre-v1.27.0 build **cannot remove the new
  name**, so a delete of such an object hangs in `Terminating` with no event and no error.
  The rule is *not* there because the migration would fail — v1.28 handles both names
  regardless. It is there so that the cluster's known-good **rollback target** is already a
  build that can remove the new name.
  - **A cluster below 2.13.157 goes through an intermediate step.** 2.13.156 pins
    provider-runtime v1.25.0; 2.13.157 **and** 2.13.158 both pin v1.27.0
    (core-provider #782). So: (1) roll to 2.13.157 or 2.13.158 — either is a valid
    intermediate; (2) let it **fully** roll out — one ReplicaSet, every pod on the new
    image; (3) only then pin 2.13.159.
  - **Why "fully", not just "roll".** During a roll a pre-v1.27 pod and a v1.28 pod run
    together and write against each other, one write per pass, until one of them is gone.
    That presents as flapping on the objects' finalizers; it is expected for the length of
    the roll and is not a fault. Skipping step 2 makes it the steady state of a
    half-finished roll.
  - *Provenance:* the v1.28 behaviour is from a source reading by the core-provider team
    (`reconciler.go:563`, `resource/api.go:186-194` in provider-runtime); the go.mod
    provider-runtime version per core-provider tag, and the #782 bump, are also theirs. This
    repo has not independently re-measured them — re-check against the tags if it matters.

### The pre-roll gate

Two scripts in [`hack/`](../../hack) are the gate. Run both before any `helm upgrade` of a live
platform; neither touches the cluster destructively, and both **require the kube context as an
argument** rather than falling back to `current-context` — which matters, because a context switched
elsewhere on the machine is invisible from here.

```bash
# 1. Does the new version add, remove, or re-own any object ON THIS CLUSTER?
hack/render-diff.sh <fromVersion> <toVersion> --from-cluster <kube-context>
#    exit 0 = no churn   2 = VOID, a render was too small to mean anything   3 = objects changed

# 2. Snapshot composition identity, to diff after the roll.
hack/capture-compositions.sh <kube-context> before.tsv
#    ... roll ...
hack/capture-compositions.sh <kube-context> after.tsv
diff <(cut -f1-4 before.tsv) <(cut -f1-4 after.tsv)
```

**Use `--from-cluster`, not `--defaults`.** A defaults render predicts nothing about a configured
cluster, and the failure is a confident wrong answer rather than an error. Measured on this estate:
`0.3.455 → 0.3.458` renders as **+1 `Secret/hyperdx-admin-creds`** against chart defaults — correct
for a default profile, because installer#526 made that gate follow `alert-provider`'s own feature —
and as **no churn at all** against the live values of a GKE cluster, which run `specialistAgents=true`. Same
version pair, opposite answers, only the value source differing. `--defaults` prints that it is not a
prediction, for exactly this reason.

**What a clean identity diff looks like.** Expect **exactly** the components whose version moved to
change uid, and nothing else: a component version bump recreates its composition CR under the new
served version. On the `0.3.458 → 0.3.459` roll (snowplow 1.12.54 → 1.12.56), 2 of 83 uids changed
and they were `snowplow` and `snowplow-crd`. Any *other* row changing uid is an uninstall/reinstall
nobody asked for, and the rows that did **not** change are the evidence — which is why the capture
takes all of them and refuses to produce a file at all if any CRD read failed.

### The post-roll gate

One more script, and it is the one that keeps a roll honest: the expected changes are declared on
the command line **before** the upgrade, so a surprising diff cannot be rationalised afterwards.

```bash
hack/verify-roll.sh <kube-context> before.tsv \
  --expect-uid-change krateo-sse-proxy \
  --expect-zero-evidence event-health --expect-zero-evidence model-configs
#    exit 0 = exactly what was declared   2 = verdict WITHHELD   3 = identity   4 = health
```

It treats `Ready=Unknown` with reason **`ZeroEvidence`** as healthy-but-unmeasured (core-provider#165,
engine 2.13.36+: the child-health rollup evaluated zero children and the engine declines to claim
health it never measured), while failing on `Ready=Unknown` for any **other** reason — an
unrecognised reason being the case nobody has planned for. `Ready=False` always fails.

> **Its own first version was structurally incapable of failing**, and that is worth knowing before
> trusting any gate here. The identity diff used `join -j1`; BSD/macOS `join` has no `-j` flag, so it
> errored to stderr and emitted zero rows — the "did anything unexpected change?" loop iterated an
> empty list and printed `ok identity matches the declared expectation exactly`. Only the detector
> proof found it: four degradations, three caught, and the one missed was the single case the tool
> exists for. The comparison is now in python and names added/removed rows instead of inferring them
> from a count mismatch. **A gate that reports "ok" makes two claims — that the thing is fine, and
> that it looked. Degrade it and check which one you are getting.**

**Also assert the value set before upgrading**, because `-f` is only as good as the file: the live
7-key set (`bootstrap`, `componentValues`, `exposure`, `features`, `hitlApproval`, `registryAuth`,
`vertexAI`), no `default:` key under any `componentValues` entry, and **no `components` key at all** —
a `.Values.components` overlay is what lets a stale pin survive a chart bump (installer#524).

**Never `--reuse-values`.** See the caveats below.

## Rollback

> **Do not use `helm rollback` to roll back component versions — validated: it does not move the platform.**

`helm rollback` reverts the **rendered chart** (the ConfigMaps that *carry* the CR spec) but
runs only `post-rollback` hooks — and the self-bootstrap hooks that merge-patch pins onto the
live CR are annotated `post-install,post-upgrade`, **not** `post-rollback` (verified in
`self-bootstrap.yaml`: 2 `post-install,post-upgrade` hook annotations, weights 0 and 20,
and 0 `post-rollback`). It also rolls back the
**bootstrap** release, not the CR-driven `installer-platform` release that
core-provider actually manages. So the live `Installer` CR — the source of truth — is never
re-patched, and the platform stays on the new versions while the Helm revision *looks* rolled
back.

**Validated live** (fresh GKE 1.36.2, default features):

| step | Helm revision | portal release | Installer CRD served |
|---|---|---|---|
| A — install `0.3.39` | 1 | `portal-1.6.0` | `v0-3-39` |
| B — `helm upgrade` → `0.3.40` | 2 | `portal-1.6.3` ✅ propagated | `v0-3-40` |
| C — **`helm rollback` to 1** | 3 (chart `0.3.39`) | **not restored to `1.6.0`** ❌ | — |
| D — `helm upgrade` down → `0.3.39` | 4 | `portal-1.6.0` ✅ restored | `v0-3-39` |

Step C is the proof: Helm reported a successful rollback to chart `0.3.39`, but portal did
**not** return to `1.6.0`. Step D — the correct procedure below — restored it, with the live
CR's portal pin back to `1.6.0` and the CRD re-serving `v0-3-39`.

### The correct rollback: down-`helm upgrade`

Roll back by upgrading to the previous chart version. It re-drives the same `post-upgrade`
hooks, which re-serve the older GVK and merge-patch the older pins onto the live CR:

```sh
helm upgrade installer \
  oci://ghcr.io/krateo-platformops/charts/installer \
  --version <previous> \
  --namespace krateo-system \
  --set bootstrap.coreProvider.enabled=true \
  --set bootstrap.waitForSynced=true \
  -f <your-live-values.yaml>
```

Validated as step D above: down-upgrading `0.3.40 → 0.3.39` moved the live CR's portal pin
back to `1.6.0`, the running release to `portal-1.6.0`, and the Installer CRD's served
version back to `v0-3-39`.

**Why this is safe for stored data.** The Installer CRD keeps a fixed **storage** version
(observed: a non-served `vacuum` version is `storage=true`) while the *served* version tracks
the chart (`v0-3-39` ⇄ `v0-3-40`). Stored `Installer` objects never migrate storage — only
the API-served version flips — so moving the served version up and back down is a pure API
re-serve, not a data migration. That is what makes a down-upgrade a clean, reversible
operation rather than a lossy one.

### Rolling back a single component (surgical)

If only one component regressed, you do not need a full down-version. Edit that entry in the
live CR directly — it is the source of truth, and core-provider reconciles it in place:

```sh
kubectl edit installers.<crVer>.composition.krateo.io installer -n krateo-system
# set spec.components[<name>].version back; save. The cdc re-renders that component's release.
```

`<crVer>` is the served version of the *running* chart (e.g. `v0-3-40`), not the version you
are pinning the component to. This is also the escape hatch when a down-upgrade is itself
blocked (e.g. the previous chart is unpublished).

## Rollback caveats

- **Going back across a release that added a component.** A component a release adds is an APPENDED entry for every
  older chart (its name is in no pins file there), so `helm upgrade` down to the release before it is refused by
  `templates/appended-entry-guard.yaml` ("REFUSING to drop the APPENDED component entry"). The remedy lives in the
  release BEFORE: its `files/allowed-component-removals.yaml` lists the names that later releases add (name, reason, and
  the URL of the pull request). So every release that adds a component puts that name into the release before it, and
  takes the name out of the list again in the release that pins it (the check reports it as stale there). Such an entry
  does nothing in a release that pins the name. It does lift the guard in the release that carries it, for a platform
  that added a component of that name by hand and then omits it from its values.
- **A pruned served version must be re-servable.** Down-upgrading re-registers the older
  CompositionDefinition, so core-provider regenerates and re-serves `v<old>` — but if the
  older *chart* was deleted from the registry, that path is gone; use the surgical CR edit.
- **Tags before 0.3.701 cannot enable `features.capabilityRoles`.** That feature pins
  `krateo-capability-roles` from `oci://ghcr.io/krateo-platformops/krateo-saas`, and every
  version below 0.7.1 was deleted from that registry on 2026-11-23 — a deliberate one-time
  purge of 107 versions across its 7 packages, approved by the user before the packages were
  made public ("delete old, then public"), not a retention policy. New versions accumulate
  normally, so 0.7.2 will sit beside 0.7.1. Measured at the time: 0.7.1 PRESENT; 0.7.0,
  0.6.3, **0.6.2**, 0.6.1, 0.6.0 and 0.5.0 all absent, and 0.6.2 absent from the default
  registry too. **0.3.700 pins 0.6.2**, so installing it — or any earlier tag — with that
  feature on fails to pull the chart. The measured clusters are unaffected: the feature is off on one
  and there is no CompositionDefinition for it, and the other adopts 0.7.1. Accepting this is the
  recommended course rather than restoring 0.6.2, since old tags are not re-installed. **Probe
  the pin's own `repo` key, not the default registry** — three probes against the wrong
  registry return "absent" for a chart that exists.
- **CRD schema shrink.** If a component's newer chart added required fields to its own CRD
  and stored CRs use them, rolling that component back to a chart whose CRD lacks those
  fields can strand the stored objects. Roll components back one minor at a time and watch
  the component's own `Synced` condition.
- **The child/trial substrate is separate.** This runbook is the **parent** platform. A
  child (vcluster) is not rolled back by any of the above; its lifecycle is the trial
  layer's concern, and its control-plane PVC is deleted on child-delete (fixed in
  `selfservice-krateo` 0.2.27), so a deleted child does not resurrect stale state.
- **Never roll core-provider below 2.13.157 on a cluster where 2.13.159 has ever run.** The
  other half of the hazard described under [Preconditions](#preconditions): live objects
  there carry only the new finalizer name, and a pre-v1.27.0 build cannot remove it. On the measured cluster
  that is **80+ CompositionDefinitions** carrying a finalizer nothing can clear. The
  installer's own teardown hook waits for zero CDs (`chart/templates/bootstrap-teardown.yaml`
  lines 70-77). It does not stop at a single all-zero read: it requires the zero state to
  hold for several consecutive polls, so a CD stuck on this finalizer never yields even one
  zero read, let alone a stable run. The hook spins its full timeout (120 polls, 5s apart)
  and then removes the only controller that could have cleared them.
  **The failure is silent.** The object sits in `Terminating` with no event and no error, so
  it reads as a slow delete — not as a wedge — and is easy to wait on for the wrong reason.
  For recovery, follow core-provider's provider-runtime `docs/log.md` under **v1.28.0**
  (read the object's finalizers, then merge-patch back only the non-runtime ones). That file
  is the authority and the procedure is deliberately not copied here.

## Verify (either direction)

```sh
# the live CR's pin for a component
kubectl get installers.<crVer>.composition.krateo.io installer -n krateo-system \
  -o jsonpath='{.spec.components[?(@.name=="portal")].version}'
# the running Helm release that pin produced
helm -n krateo-system list -A | grep '^portal '
# the served CRD version tracks the chart version
kubectl get crd installers.composition.krateo.io -o jsonpath='{.spec.versions[?(@.served)].name}'
```

The pin, the release, and (for the Installer CRD) the served version must all agree with the
chart version you intend to be on. If the Helm revision moved but these did not, you used
`helm rollback` — down-upgrade instead.
