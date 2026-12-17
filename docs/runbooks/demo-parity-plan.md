---
type: Runbook
title: Demo parity plan — moving the parent from installer 0.3.711
description: Ordering, restarts and risks for bringing krateo-demo's parent from installer 0.3.711 (core-provider 2.13.130) to a current tag — 52 component versions — with a staged recommendation and the two prerequisites that were measured rather than assumed.
tags: [runbook, demo, parity, upgrade, installer, ordering]
timestamp: 2026-11-30T00:00:00Z
---

# Demo parity plan — for Diego's decision, 2026-12-01 after the take

**Status:** draft for decision. Nothing in here has been executed. Every number is measured, and
every unmeasured claim is labelled.

## The question

Move demo's parent from installer `0.3.711` to a current tag in one step, or advance components in
stages? Five separate asks converge on this, and they are symptoms of one gap rather than five
independent items.

## The gap, measured

```
demo   installer chart 0.3.711   ->  core-provider dependency 2.13.130
057    installer chart 0.3.738   ->  core-provider 2.13.144 live
main                             ->  core-provider 2.13.144

0.3.711 -> 0.3.738:  52 component versions move
                      0 components added, 0 removed  (93 entries both sides)
                      core-provider + core-provider-crds  2.13.130 -> 2.13.144
```

The components the asks name:

```
                              0.3.711      0.3.738
krateo-observability          0.1.59       0.1.69     (live on demo: 0.1.45)
otel-collector-daemonset      0.1.36       0.1.40     (live on demo: 0.1.30)
otel-collector-deployment     0.3.24       0.3.25     (live on demo: 0.3.24)
snowplow                      1.12.76      1.12.87
portal                        1.8.187      1.8.245
frontend                      1.8.97       1.8.137
alert-provider                0.2.85       0.2.89
```

Note demo's **live** versions differ from what 0.3.711 pins, because demo has been advanced by hand.
Today's parent roll moved frontend to 1.8.137 and the portal line to 1.8.245 as values overrides on
top of the 0.3.711 chart.

## What a parent move actually requires — from the component owners

### krateo-observability 0.1.45 -> 0.1.70 (owner: observability, read-only analysis delivered)

**No render blockers.** `helm template` 0.1.70 against demo's live values exits 0; no old-key guard
fires. The 0.1.46 MongoDB guard needs Secret `mongodb-hyperdx-credentials` with a `uri` key — it
exists on demo. Demo's componentValues carry only the 50Gi ClickHouse volume (live PVC is already
50Gi, so no resize) and no inline chops hash, so the 0.1.59 refusal does not trigger.

**Hard prerequisites, to roll BEFORE or WITH it:**

```
otel-collector-daemonset  >= 0.1.39   demo runs 0.1.30
   otherwise the new Metric clickhouse-disk-available has no data, and
   sre-clickhouse-disk-headroom -- a `below` alert -- FALSE-FIRES on the empty window
otel-collector-deployment >= 0.3.25   demo runs 0.3.24
   otherwise the three new CompositionDefinition alerts are silently blind
alert-provider: demo's 0.2.83 is fine (needs >= 0.2.69)
```

**Restarts, once each:** HyperDX Deployment (2.35.0 -> 2.46.0, readiness `/health` -> `/ready`, plus
the dashboard-watcher sidecar at 256Mi and a new SA); ClickHouseCluster (new env, 4 new users,
grants, profiles, logger moved, `default` -> OPEN with an empty-password hash) — **single replica, so
ClickHouse is briefly DOWN and the collectors retry**; MongoDBCommunity (cacheSizeGB 0.25, mongod
512Mi/1Gi). Keeper: labels only, no restart.

**Data:** no loss, no DDL beyond `CREATE DATABASE IF NOT EXISTS cmp`. Live `otel_*` and
`krateo_audit` untouched. System log TTLs unchanged. No PVC change. New ClickHouse users
(usage_collector, exec_reader, chops, chlog-writer) and four new Secrets generated once and kept by
Helm. `default` stays open; a client sending a non-empty password to it gets 516, and none is known.

**Counts:** 21 added, 1 removed, 10 changed.

**Flagged unverified by the owner, carried here unchanged:** (1) the HyperDX 2.35 -> 2.46 jump has no
MongoDB migration step in any note, and has not been done on a live cluster; (2) whether demo's
composition controller RBAC can create the new Namespace, Role and RoleBinding — 057 did with the
same controller, but demo's installer is older; (3) portal/snowplow against the new users, which need
nothing in this roll.

### The group rename (owners: authn + keycloak-provider-kog; Diego decided it tonight)

demo adopts 057's names: `platform-admins` -> `admins`, the realm gains `devs` and `sre`,
`allowedGroups` becomes `[admins, devs, sre, tenants]`.

These are the BARE names. If the full-path groups migration is ever applied, the dual window (about
26h) needs both forms in every binding and in `allowedGroups` (`admins` and `/admins`, and so on);
the bare forms go in a later cleanup roll. That migration is not part of this rename.

**I measured a prerequisite nobody had on the list.** SubjectAccessReview on demo for
`get layouts.widgets.templates.krateo.io -n krateo-system`:

```
admins             -> no      <- an admins user CANNOT load the portal shell
sre                -> yes
tenants            -> yes
devs               -> no
nonexistent-group  -> no      CONTROL: the mechanism is not blanket-yes
admins on secrets  -> no      CONTROL: admins is not blanket-yes either
```

The live RoleBindings explain it: `tenants-read-portal-shell` exists, with no `admins` equivalent;
`sre` passes through `sre-get-list-portal-and-alerts-in-krateo-namespace`.

```
componentValues[portal].readerGroups            ["tenants"]
componentValues[blueprints-page].readerGroups   ["admins","devs","tenants"]
componentValues[compositions-page].readerGroups ["admins","devs","tenants"]
componentValues[dashboard-page].readerGroups    ["admins","devs","tenants"]
```

**So after the rename an admins user would reach pages they cannot load a shell for — which presents
as a broken portal, not as a permissions message.**

**ORDERING CONSTRAINT: `componentValues.portal.readerGroups` must gain `admins` BEFORE or WITH the
rename, never after.** Recommended value on demo: `["admins","sre","tenants"]` — 057's two plus
demo's SaaS group, which is load-bearing on demo and absent on 057. It is a values leaf, not a chart
change, so it can share the realm window.

**Limit of that measurement:** `--as-group` tests Kubernetes RBAC for a group name. It does not prove
Keycloak will issue `admins` in a token, nor that authn maps it. authn reports that half is already
shown on 057 — authn passes the Keycloak groups claim through unchanged, and a 09:50Z audit record on
057 carried `roles ["admins", ...]` — and will confirm on demo from the first post-rename sign-in.

### Other converging items

```
snowplow 1.12.76 -> >= 1.12.87        S7 needs it; 0.3.738 pins 1.12.87
portal 1.8.246+                        S11 step C; requires krateo-observability >= 0.1.57,
                                       so it unblocks only AFTER the observability move
user-layouts component                 S7
identity-lifecycle >= 0.6.0            demo runs 0.4.3; needed before access requests
selfservice-krateo 0.2.80 -> 0.2.81    step 3d, proven on a disposable replica by acmp
```

**Never bundled:** acmp's tenant-policy handover gets its own window. That is not negotiable here.

## Recommendation

**Staged, in this order — not a single parent move.**

```
STAGE 1  the two collectors, as a values roll on the 0.3.711 chart
         otel-collector-daemonset -> 0.1.40, otel-collector-deployment -> 0.3.25
         WHY FIRST: without them the new disk metric has no data and a `below` alert
         false-fires. Cheap, no stateful restart, independently verifiable.

STAGE 2  krateo-observability 0.1.45 -> 0.1.70, alone
         WHY ALONE: three stateful restarts including a single-replica ClickHouse that
         goes briefly DOWN, plus two of the owner's three unverified items land here.
         A tag carrying anything else makes a failure unattributable.

STAGE 3  the group rename + portal.readerGroups ["admins","sre","tenants"], one window
         WHY TOGETHER: the readerGroups leaf must not land after the rename.
         WHY NOT EARLIER: it touches tenant sign-in on the film cluster.

STAGE 4  step 3d, selfservice-krateo 0.2.81
         Already proven in-place on a disposable replica. Independent of the above.

STAGE 5  the parent chart move to a current tag, once 1-4 have landed
         By then the 52-component delta is mostly already applied as overrides, so the
         parent move becomes a reconciliation rather than 52 simultaneous changes.

SEPARATE acmp's tenant-policy handover, its own window, never bundled.
```

**Why staged beats a single parent move.** A parent move applies all 52 component changes plus
core-provider 2.13.130 -> 2.13.144 in one reconcile, on the cluster the film runs on. Today's
experience is the argument: a roll I had described to three people as "scoped" turned out to touch 27
entries, and would have moved 21 components backwards, because the release's values had frozen at the
last roll while the CR advanced. That was caught by auditing every entry against (override, else baked
pin) before rolling. **A 52-component move has the same shape and 52 chances to surprise.**

**What staging costs:** five windows instead of one, and demo stays on an old parent longer. Stage 5
remains necessary eventually — staging does not remove it, it shrinks it.

## Two things I will not decide

1. **Whether demo's parent goes to 0.3.738 or a later tag.** 0.3.738 pins observability 0.1.69, not
   0.1.70. If 0.1.70 is wanted, the parent needs a tag that carries it, which does not exist yet.
2. **Any window on demo.** Every roll above needs Diego's direct go, per roll.

## Open, not blocking

- demo runs core-provider 2.13.130, so core-provider #733 (which clears the
  `MigratedValuesValid=False` false positive on `selfservice-krateo`) is 20 releases away and only
  arrives with a parent move. The condition is harmless and acmp's rehearsal will report it.
- **core-provider's portal floor is unenforced for the whole published range.** core-provider
  2.13.108-2.13.151 require portal >= 1.8.133 (the CD reason registry, #557, rendered by portal from
  1.8.133 via portal#457) but **none of those charts declares `krateo.io/requires-portal`**, so
  `check-chart-requires-floors.py` passes them silently. core-provider is adding the annotation from
  their next tag onward; published charts cannot gain it without re-tagging. **Closing the gap for the
  old range needs a rule on this side** -- a declared "core-provider >= 2.13.108 requires portal >=
  1.8.133" entry that the gate reads. TAG 3 is unaffected: it pins 2.13.150 with portal 1.8.247.
- `check-tag-scope.py` exists in this repo and **no workflow invokes it**. It was written to refuse a
  tag carrying more than its author declared — the exact 2026-11-25 failure its docstring records.
  Found tonight while testing the new roll-order gate. Fixing it is a one-workflow change.
